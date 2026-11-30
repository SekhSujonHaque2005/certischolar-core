"""Operator-controlled OCR reprocessing with immutable prior results."""

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from certischolar.api import APIError, json_object, page, text_value

from .models import ApplicationStatus, Document, DocumentOCR, DocumentProfile
from .profile_rules import published_profile
from .views import scoped_document
from .workflow import REVIEW_STATES, accessible_application, command, complete_command, enforce_version, etag, event, latest_document


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.REVIEWER, Role.ADMIN)
def ocr_runs(request, document_id):
    document = scoped_document(request, document_id)
    if request.method == "GET":
        return page(request, document.ocr_revisions.defer("pages", "credential_check"), lambda row: {
            "id": row.pk, "status": row.state, "reason": row.reason, "attempts": row.attempts,
            "finishedAt": row.finished_at.isoformat() if row.finished_at else None,
            "archivedAt": row.archived_at.isoformat(),
        })
    if not settings.DOCUMENT_OCR_ENABLED:
        raise APIError(503, "Document OCR is disabled.")
    payload = json_object(request, allowed={"reason"})
    reason = text_value(payload, "reason", 500, required=True)
    with transaction.atomic():
        app = accessible_application(request, document.application_id, lock=True)
        record = command(request, "retry-document-ocr", {"document": str(document.pk), "reason": reason})
        if record and record.resource_id:
            return JsonResponse({"documentId": str(document.pk), "queued": True}, status=202, headers={"ETag": etag(app)})
        enforce_version(request, app, required=True)
        current = latest_document(app, document.doc_type)
        if (
            current is None or current.pk != document.pk or document.storage_backend == Document.Storage.LEGACY
            or app.status not in REVIEW_STATES | {ApplicationStatus.DRAFT}
        ):
            raise APIError(409, "Only a current, stored document in intake or review can be reprocessed.")
        job = DocumentOCR.objects.select_for_update().filter(document=document).first()
        if job and job.state in {DocumentOCR.State.QUEUED, DocumentOCR.State.PROCESSING}:
            raise APIError(409, "The OCR worker already owns a pending run.")
        archived = None
        if job:
            archived = document.ocr_revisions.create(
                state=job.state, reason=job.reason, pages=job.pages, credential_check=job.credential_check,
                profile_snapshot=job.profile_snapshot, request_id=job.request_id, attempts=job.attempts,
                classification=job.classification, finished_at=job.finished_at,
            )
        DocumentOCR.objects.update_or_create(document=document, defaults={
            "state": DocumentOCR.State.QUEUED, "reason": "", "pages": [], "credential_check": {},
            "attempts": 0, "lease": None, "lease_expires_at": None, "finished_at": None,
            "available_at": timezone.now(), "request_id": request.request_id,
            "profile_snapshot": published_profile(app.applicant.tenant_id, document.doc_type, DocumentProfile.Kind.EXTRACTION),
            "classification": {},
        })
        app.save(update_fields=["updated_at"])
        event(request, app, "document.ocr_requeued", document_id=str(document.pk), reason=reason,
              archived_revision=archived.pk if archived else None)
        complete_command(record, document.pk)
    return JsonResponse({"documentId": str(document.pk), "queued": True}, status=202, headers={"ETag": etag(app)})


@require_GET
@require_roles(Role.REVIEWER, Role.ADMIN)
def archived_ocr_run(request, document_id, revision_id):
    document = scoped_document(request, document_id)
    run = get_object_or_404(document.ocr_revisions, pk=revision_id)
    return JsonResponse({
        "id": run.pk, "status": run.state, "reason": run.reason, "pages": run.pages,
        "classification": run.classification, "profile": run.profile_snapshot,
        "credentialEvidence": run.credential_check,
        "finishedAt": run.finished_at.isoformat() if run.finished_at else None,
        "archivedAt": run.archived_at.isoformat(),
    })
