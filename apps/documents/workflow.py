"""Application scope, immutability, and workflow command helpers."""

import hashlib
import json
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.identity.models import Role
from apps.evaluations.models import SchemePolicy
from apps.notifications.models import EmailOutbox, InboxNotification
from apps.notifications.publisher import queue_email_notification
from certischolar.api import APIError, idempotency_key

from .models import Application, ApplicationStatus, Document, WorkflowCommand, WorkflowEvent
from .profile_rules import published_grading

REVIEW_STATES = {
    ApplicationStatus.SUBMITTED, ApplicationStatus.DOCUMENTS_PENDING,
    ApplicationStatus.PROCESSING, ApplicationStatus.UNDER_REVIEW,
    ApplicationStatus.NEEDS_REUPLOAD, ApplicationStatus.ELIGIBILITY_PENDING,
}
COMMITTEE_STATES = {
    ApplicationStatus.COMMITTEE_REVIEW, ApplicationStatus.FINAL_AWARDED,
    ApplicationStatus.FINAL_NOT_AWARDED, ApplicationStatus.DEFERRED,
}
UPLOAD_STATES = {
    ApplicationStatus.DRAFT, ApplicationStatus.SUBMITTED, ApplicationStatus.DOCUMENTS_PENDING,
    ApplicationStatus.NEEDS_REUPLOAD, ApplicationStatus.UNDER_REVIEW,
}


def visible_applications(user, *, documents=False):
    rows = Application.objects.filter(applicant__tenant_id=user.tenant_id).select_related("applicant", "scheme")
    if user.role == Role.STUDENT:
        rows = rows.filter(applicant=user)
    elif user.role == Role.REVIEWER:
        rows = rows.filter(assigned_reviewer=user).exclude(status=ApplicationStatus.DRAFT)
    elif user.role == Role.COMMITTEE:
        rows = rows.filter(committee_members=user, status__in=COMMITTEE_STATES)
    elif user.role != Role.ADMIN:
        rows = rows.none()
    return rows.prefetch_related("documents__extracted_fields") if documents else rows


def accessible_application(request, pk, *, lock=False, documents=False):
    rows = visible_applications(request.portal_user, documents=documents)
    if lock:
        rows = rows.select_for_update(of=("self",))
    return get_object_or_404(rows, pk=pk)


def event(request, application, name, **details):
    WorkflowEvent.objects.create(
        application=application, actor=request.portal_user, event=name,
        details=details, request_id=request.request_id,
    )


def etag(application):
    return '"' + hashlib.sha256(application.updated_at.isoformat().encode("ascii")).hexdigest() + '"'


def enforce_version(request, application, *, required=False):
    supplied = request.headers.get("If-Match")
    if not supplied and required:
        raise APIError(428, "If-Match is required. Refresh the application before submitting changes.")
    if supplied and supplied != etag(application):
        raise APIError(412, "The application has changed. Refresh it and try again.")


def application_response(request, application, *, status=200, replayed=False):
    headers = {"ETag": etag(application)}
    if replayed:
        headers["Idempotency-Replayed"] = "true"
    return JsonResponse(
        application.to_dict(include_documents=True, include_internal=request.portal_user.role != Role.STUDENT),
        status=status, headers=headers,
    )


def command(request, operation, payload):
    key = idempotency_key(request)
    if not key:
        return None
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    row, created = WorkflowCommand.objects.get_or_create(
        actor=request.portal_user, operation=operation, key=key,
        defaults={"fingerprint": fingerprint},
    )
    if not created and row.fingerprint != fingerprint:
        raise APIError(409, "The idempotency key was already used for a different request.")
    return row


def complete_command(row, resource_id):
    if row:
        row.resource_id = resource_id
        row.save(update_fields=["resource_id"])


def declared_values(data):
    result = {}
    if "declared_percentage" in data:
        value = data["declared_percentage"]
        if value is None or value == "":
            result["declared_percentage"] = None
        else:
            try:
                pct = Decimal(str(value))
                if not pct.is_finite() or not 0 <= pct <= 100 or pct.quantize(Decimal("0.01")) != pct:
                    raise ValueError
            except (InvalidOperation, ValueError):
                raise APIError(400, "declared_percentage must be between 0 and 100 with up to two decimal places.") from None
            result["declared_percentage"] = pct
    if "declared_annual_income" in data:
        value = data["declared_annual_income"]
        if value is None or value == "":
            result["declared_annual_income"] = None
        else:
            integer = str(value)
            if not (integer.isascii() and integer.isdecimal() and len(integer) <= 10 and int(integer) <= 2_147_483_647):
                raise APIError(400, "declared_annual_income must be a non-negative whole number.")
            result["declared_annual_income"] = int(integer)
    return result


def require_open_scheme(scheme):
    if not scheme.is_active or scheme.deadline < timezone.localdate():
        raise APIError(409, "The scheme is closed for new submissions.")


def capture_policy(scheme, tenant_id=None, *, include_published=True):
    if tenant_id is not None and include_published:
        policy = SchemePolicy.objects.filter(
            scheme=scheme, tenant_id=tenant_id, status=SchemePolicy.Status.PUBLISHED,
        ).first()
        if policy:
            return {
                **policy.scheme_snapshot, "version": str(policy.id), "governed_policy": policy.definition,
            }
    values = {
        "scheme_code": scheme.code,
        "academic_cycle": scheme.academic_cycle,
        "benefit": scheme.benefit_summary,
        "quota_seats": scheme.quota_seats,
        "minimum_percentage": str(scheme.min_percentage) if scheme.min_percentage is not None else None,
        "maximum_income": scheme.max_annual_income,
        "requires_income_cert": scheme.requires_income_cert,
        "requires_category_cert": scheme.requires_category_cert,
        "required_documents": scheme.required_documents if isinstance(scheme.required_documents, list) else [],
        "min_documents_required": scheme.min_documents_required,
    }
    if tenant_id is not None and (grading := published_grading(tenant_id)):
        values["grading_profiles"] = grading
    return {**values, "version": hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()}


def notify_student(application, template):
    InboxNotification.objects.create(recipient=application.applicant, application=application, kind=template)
    queue_email_notification(
        to_email=application.applicant.email,
        template_name=template,
        recipient_name=application.applicant.full_name,
        scheme_title=application.scheme.title,
        app_number=application.application_number,
        portal_url=settings.STUDENT_PORTAL_URL,
        tenant_id=application.applicant.tenant_id,
        priority=EmailOutbox.PRIORITY_HIGH,
    )


def notify_assigned_staff(application, user, template):
    portal_url = settings.REVIEWER_PORTAL_URL if user.role == Role.REVIEWER else settings.COMMITTEE_PORTAL_URL
    queue_email_notification(
        to_email=user.email, template_name=template, recipient_name=user.full_name,
        scheme_title=application.scheme.title, app_number=application.application_number,
        portal_url=portal_url, tenant_id=user.tenant_id, priority=EmailOutbox.PRIORITY_HIGH,
    )


def latest_document(application, doc_type, custom_label: str = ""):
    rows = application.documents.filter(doc_type=doc_type).exclude(storage_backend=Document.Storage.LEGACY)
    if custom_label:
        rows = rows.filter(custom_label__iexact=custom_label.strip())
    return rows.first()
