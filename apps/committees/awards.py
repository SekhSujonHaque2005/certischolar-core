"""Offer responses, recertification and recorded benefit milestones."""

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from apps.documents.models import ApplicationStatus, Document, DocumentVerificationReview
from apps.documents.workflow import accessible_application, command, complete_command, enforce_version, etag, event, latest_document
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.models import AcademicCycle
from apps.institutions.operations import date_value, require_permission, require_revision, resource
from certischolar.api import APIError, json_object, page, text_value, uuid_value

from .models import AwardMilestone, AwardOffer, AwardRenewal, ScholarPassport

MANAGE = "committees.manage_award_lifecycle"


def award(request, application_id, *, lock=False):
    app = accessible_application(request, application_id, lock=lock)
    return app, get_object_or_404(ScholarPassport, application=app, application__status=ApplicationStatus.FINAL_AWARDED)


def offer_response(app, offer):
    expires = offer.expires_on if offer else None
    status = (offer.response if offer else "") or (
        "EXPIRED" if expires and expires < timezone.localdate() else "OFFERED"
    )
    return JsonResponse({
        "applicationId": str(app.pk), "status": status, "expiresOn": expires.isoformat() if expires else None,
        "respondedAt": offer.responded_at.isoformat() if offer and offer.responded_at else None,
    }, headers={"ETag": etag(app)})


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT, Role.ADMIN)
def offer(request, application_id):
    if request.method == "GET":
        app, passport = award(request, application_id)
        return offer_response(app, AwardOffer.objects.filter(passport=passport).first())
    is_student = request.portal_user.role == Role.STUDENT
    if not is_student:
        require_permission(request.portal_user, MANAGE)
    body = json_object(request, allowed={"response"} if is_student else {"expires_on", "reason"})
    with transaction.atomic():
        app, passport = award(request, application_id, lock=True)
        record = command(request, "award-offer", {"application": str(app.pk), **body})
        current = AwardOffer.objects.filter(passport=passport).first()
        if record and record.resource_id:
            return offer_response(app, current)
        enforce_version(request, app, required=True)
        if current and current.response:
            raise APIError(409, "The award offer already has a final response.")
        if is_student:
            choice = text_value(body, "response", 16, required=True)
            if choice not in AwardOffer.Response.values:
                raise APIError(400, "Choose ACCEPTED or DECLINED.")
            if current and current.expires_on and current.expires_on < timezone.localdate():
                raise APIError(409, "The offer expired.")
            current, _ = AwardOffer.objects.update_or_create(
                passport=passport, defaults={"response": choice, "responded_at": timezone.now()},
            )
            event(request, app, "award.offer_responded", response=choice)
        else:
            expires = date_value(body.get("expires_on"), "expires_on")
            reason = text_value(body, "reason", 500, required=True)
            if expires < timezone.localdate():
                raise APIError(400, "The offer must expire today or later.")
            current, _ = AwardOffer.objects.update_or_create(passport=passport, defaults={"expires_on": expires})
            event(request, app, "award.offer_deadline_changed", expires_on=expires.isoformat(), reason=reason)
        app.save(update_fields=["updated_at"])
        complete_command(record, passport.pk)
    return offer_response(app, current)


def require_accepted(passport):
    if not AwardOffer.objects.filter(passport=passport, response=AwardOffer.Response.ACCEPTED).exists():
        raise APIError(409, "An accepted offer is required.")


def renewal_data(row):
    return {
        "id": str(row.pk), "cycleId": str(row.cycle_id), "evidenceId": str(row.evidence_id),
        "status": row.status, "reason": row.reason, "updatedAt": row.updated_at.isoformat(),
    }


def current_evidence(row):
    latest = latest_document(row.application, row.doc_type)
    finding = row.verification_reviews.first()
    return bool(latest and latest.pk == row.pk and finding and finding.result == DocumentVerificationReview.Result.CONSISTENT
                and finding.document_sha256 == row.sha256_checksum)


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT, Role.ADMIN)
def renewals(request, application_id):
    if request.method == "GET":
        _, passport = award(request, application_id)
        return page(request, passport.renewals.all(), renewal_data)
    if request.portal_user.role != Role.STUDENT:
        raise APIError(403, "Only the recipient can submit renewal evidence.")
    body = json_object(request, allowed={"cycle_id", "evidence_id"})
    cycle_id = uuid_value(body.get("cycle_id"), "cycle_id")
    evidence_id = uuid_value(body.get("evidence_id"), "evidence_id")
    with transaction.atomic():
        app, passport = award(request, application_id, lock=True)
        require_accepted(passport)
        tenant = request.portal_user.tenant_id
        cycle = get_object_or_404(AcademicCycle, institution_id=tenant, pk=cycle_id)
        if cycle.code == passport.academic_cycle or cycle.ends_on < timezone.localdate():
            raise APIError(409, "Renewal requires a later academic cycle.")
        evidence = get_object_or_404(
            Document.objects.exclude(storage_backend=Document.Storage.LEGACY).select_related("application"),
            pk=evidence_id, application__applicant=request.portal_user,
        )
        row, created = passport.renewals.get_or_create(
            cycle=cycle, defaults={"evidence": evidence, "evidence_checksum": evidence.sha256_checksum},
        )
        if not created and row.evidence_id != evidence.pk:
            raise APIError(409, "A renewal has already been submitted for this cycle.")
        if created:
            event(request, app, "award.renewal_submitted", renewal_id=str(row.pk), cycle=cycle.code)
    return resource(row, renewal_data, status=201 if created else 200)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def review_renewal(request, application_id, renewal_id):
    require_permission(request.portal_user, MANAGE)
    body = json_object(request, allowed={"status", "reason"})
    status = text_value(body, "status", 16, required=True)
    reason = text_value(body, "reason", 500, required=True)
    if status not in {AwardRenewal.Status.APPROVED, AwardRenewal.Status.REJECTED}:
        raise APIError(400, "Choose APPROVED or REJECTED.")
    with transaction.atomic():
        app, passport = award(request, application_id, lock=True)
        row = get_object_or_404(passport.renewals.select_for_update().select_related("evidence__application"), pk=renewal_id)
        require_revision(request, row)
        if row.status != AwardRenewal.Status.SUBMITTED:
            raise APIError(409, "The renewal already has a recorded decision.")
        if status == AwardRenewal.Status.APPROVED and (
            row.evidence_checksum != row.evidence.sha256_checksum or not current_evidence(row.evidence)
            or row.cycle.ends_on < timezone.localdate()
        ):
            raise APIError(409, "Approval requires current reviewed evidence and a valid renewal cycle.")
        row.status, row.reason, row.reviewed_by = status, reason, request.portal_user
        row.save(update_fields=["status", "reason", "reviewed_by", "updated_at"])
        event(request, app, "award.renewal_decided", renewal_id=str(row.pk), status=status, reason=reason)
    return resource(row, renewal_data)


def milestone_data(row):
    return {
        "id": str(row.pk), "kind": row.kind, "effectiveOn": row.effective_on.isoformat(),
        "createdAt": row.created_at.isoformat(),
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT, Role.ADMIN)
def milestones(request, application_id):
    if request.method == "GET":
        _, passport = award(request, application_id)
        return page(request, passport.milestones.all(), milestone_data)
    if request.portal_user.role != Role.ADMIN:
        raise APIError(403, "Only authorised staff can record a benefit milestone.")
    require_permission(request.portal_user, MANAGE)
    payload = json_object(request, allowed={"kind", "reference", "effective_on"})
    kind = text_value(payload, "kind", 24, required=True)
    reference = text_value(payload, "reference", 120, required=True)
    effective = date_value(payload.get("effective_on"), "effective_on")
    sequence = AwardMilestone.Kind.values
    if kind not in sequence:
        raise APIError(400, "Choose SCHEDULED, RECORDED_DISBURSEMENT or RECONCILED.")
    with transaction.atomic():
        app, passport = award(request, application_id, lock=True)
        require_accepted(passport)
        record = command(request, "award-milestone", {"application": str(app.pk), **payload})
        if record and record.resource_id:
            return JsonResponse(milestone_data(get_object_or_404(passport.milestones, pk=record.resource_id)), status=201)
        enforce_version(request, app, required=True)
        earlier = passport.milestones.last()
        expected = 0 if earlier is None else sequence.index(earlier.kind) + 1
        if sequence.index(kind) != expected or (earlier and effective < earlier.effective_on):
            raise APIError(409, "Milestones must follow the recorded sequence and dates.")
        row = passport.milestones.create(kind=kind, reference=reference, effective_on=effective, actor=request.portal_user)
        app.save(update_fields=["updated_at"])
        event(request, app, "award.milestone_recorded", milestone_id=str(row.pk), kind=kind)
        complete_command(record, row.pk)
    return JsonResponse(milestone_data(row), status=201, headers={"ETag": etag(app)})
