"""Scoped consent and audit evidence for reviewer-operated official lookups."""

import re
from datetime import timedelta

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from certischolar.api import APIError, json_object, text_value

from .models import ApplicationStatus, DocumentSourceCheck
from .official_sources import SOURCES
from .views import APPLICATION_ROLES, require_reviewable_document, scoped_document
from .workflow import REVIEW_STATES, accessible_application, etag, event, latest_document

CONSENT_LIFETIME = timedelta(days=7)


def source_record(request, check):
    data = {
        "id": str(check.id), "source": check.source, "method": "REVIEWER_RECORDED",
        "outcome": check.outcome,
        "consentStatus": (
            "REVOKED" if check.revoked_at else
            "EXPIRED" if check.consent_expires_at <= timezone.now() else "ACTIVE"
        ),
        "consentExpiresAt": check.consent_expires_at.isoformat(),
        "checkedAt": check.checked_at.isoformat() if check.checked_at else None,
    }
    if request.portal_user.role != Role.STUDENT:
        data.update(reference=check.reference, rationale=check.rationale, documentSha256=check.document_sha256)
    return data


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(*APPLICATION_ROLES)
def document_source_checks(request, document_id):
    document = scoped_document(request, document_id)
    sources = {code: source for code, source in SOURCES.items() if document.doc_type in source["types"]}
    if request.method == "GET":
        jurisdiction = text_value(request.GET, "jurisdiction", 32)
        if jurisdiction and not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", jurisdiction):
            raise APIError(400, "Use an issuing jurisdiction such as punjab, bihar, or tamil-nadu.")
        options = [
            {"code": code, "name": source["name"], "officialUrl": source["officialUrl"],
             "jurisdiction": source["jurisdiction"]}
            for code, source in sources.items()
            if not jurisdiction or source["jurisdiction"] in (jurisdiction, "india")
        ]
        return JsonResponse({"sources": options, "checks": [
            source_record(request, check) for check in document.source_checks.all()[:20]
        ]})
    if request.portal_user.role != Role.STUDENT:
        raise APIError(403, "Only the document owner can authorize a source check.")
    data = json_object(request, allowed={"source", "consent"})
    source = text_value(data, "source", 32, required=True)
    if source not in sources or data.get("consent") is not True:
        raise APIError(400, "Choose a supported source and explicitly consent to checking this document for this application.")

    with transaction.atomic():
        app = accessible_application(request, document.application_id, lock=True)
        latest = latest_document(app, document.doc_type)
        if latest is None or latest.pk != document.pk or app.status not in REVIEW_STATES | {ApplicationStatus.DRAFT}:
            raise APIError(409, "Source checks are available for the current document during intake or review.")
        now = timezone.now()
        existing = document.source_checks.filter(
            source=source, outcome=DocumentSourceCheck.Outcome.PENDING,
            revoked_at__isnull=True, consent_expires_at__gt=now,
        ).first()
        if existing is not None:
            return JsonResponse(source_record(request, existing))
        check = document.source_checks.create(
            source=source, document_sha256=document.sha256_checksum, consent_expires_at=now + CONSENT_LIFETIME,
        )
        event(request, app, "document.source_check_authorized", source=source, check_id=str(check.id),
              document_id=str(document.id), purpose="scholarship_document_authenticity", notice_version="source-check-v1")
    return JsonResponse(source_record(request, check), status=201)


@csrf_exempt
@require_http_methods(["PATCH", "DELETE"])
@require_roles(Role.STUDENT, Role.REVIEWER)
def document_source_check(request, document_id, check_id):
    student = request.portal_user.role == Role.STUDENT
    if (request.method == "DELETE") != student:
        raise APIError(403, "The owner can revoke consent and the assigned reviewer can record a check.")
    document = scoped_document(request, document_id)
    with transaction.atomic():
        app = accessible_application(request, document.application_id, lock=True)
        check = get_object_or_404(document.source_checks, pk=check_id)
        now = timezone.now()
        if student:
            if check.revoked_at is None:
                check.revoked_at = now
                check.save(update_fields=["revoked_at"])
                event(request, app, "document.source_check_revoked", check_id=str(check.id))
            return JsonResponse(source_record(request, check))

        require_reviewable_document(request, app, document, require_version=True)
        data = json_object(request, allowed={"outcome", "reference", "rationale"})
        outcome = text_value(data, "outcome", 24, required=True)
        reference = text_value(data, "reference", 120, required=True)
        rationale = text_value(data, "rationale", 1000, required=True)
        if outcome not in DocumentSourceCheck.Outcome.values or outcome == DocumentSourceCheck.Outcome.PENDING:
            raise APIError(400, "Choose MATCH_RECORDED, MISMATCH_RECORDED, or SOURCE_UNAVAILABLE.")
        if check.revoked_at or check.consent_expires_at <= now:
            raise APIError(409, "The source-check authorization is no longer active.")
        if check.outcome != DocumentSourceCheck.Outcome.PENDING:
            raise APIError(409, "A recorded source-check finding is immutable.")
        check.outcome, check.reference, check.rationale = outcome, reference, rationale
        check.checked_at, check.reviewer = now, request.portal_user
        check.save(update_fields=["outcome", "reference", "rationale", "checked_at", "reviewer"])
        app.save(update_fields=["updated_at"])
        event(request, app, "document.source_check_recorded", check_id=str(check.id), source=check.source,
              outcome=outcome, document_id=str(document.id))
    return JsonResponse(source_record(request, check), headers={"ETag": etag(app)})
