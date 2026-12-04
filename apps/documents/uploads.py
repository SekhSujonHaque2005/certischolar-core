"""Resumable intake using bounded, private staging and verified finalization."""

import hashlib
import re
from datetime import timedelta
from pathlib import PurePosixPath

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.identity.authentication import require_roles, require_verified_onboarding
from apps.identity.models import Role
from apps.institutions.models import LegalHold
from certischolar.api import APIError, json_object, page, text_value

from .models import Document, DocumentType, DocumentUploadSession
from .storage import MAX_UPLOAD_BYTES, inspected_upload
from .views import APPLICATION_ROLES, intake_document, uploaded_response
from .workflow import UPLOAD_STATES, accessible_application, command, complete_command, event

CHUNK_SIZE = 256 * 1024
STAGING_LIFETIME = timedelta(hours=24)
SUPPORTED_TYPES = {"application/pdf", "image/png", "image/jpeg"}


def expired_sessions(rows, now):
    holds = LegalHold.objects.filter(
        student_id=OuterRef("application__applicant_id"),
        institution_id=OuterRef("application__applicant__tenant_id"), released_at__isnull=True,
    )
    return rows.filter(expires_at__lte=now).filter(~Exists(holds))


def upload_data(row):
    return {
        "id": str(row.pk), "applicationId": str(row.application_id), "docType": row.doc_type,
        "expectedSize": row.expected_size, "nextOffset": row.received_size, "chunkSize": CHUNK_SIZE,
        "documentId": str(row.document_id) if row.document_id else None,
        "expiresAt": row.expires_at.isoformat(),
    }


def session_response(row, status=200):
    return JsonResponse(upload_data(row), status=status, headers={
        "Location": f"/api/v1/applications/{row.application_id}/uploads/{row.pk}/",
    })


def upload_row(app, upload_id, *, lock=False):
    query = app.upload_sessions.all()
    return get_object_or_404(query.select_for_update() if lock else query, pk=upload_id)


def require_open(app, upload=None):
    if upload is not None and upload.expires_at <= timezone.now():
        raise APIError(410, "The upload session expired. Start a new upload.")
    if app.status not in UPLOAD_STATES or (upload is not None and upload.document_id):
        raise APIError(409, "The upload is closed.")


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def begin_upload(request, application_id):
    require_verified_onboarding(request.portal_user, "Complete onboarding verification before uploading application documents.")
    data = json_object(request, allowed={"doc_type", "file_name", "mime_type", "size", "sha256"})
    doc_type = text_value(data, "doc_type", 32, required=True)
    mime_type = text_value(data, "mime_type", 100, required=True)
    file_name = text_value(data, "file_name", 200, required=True)
    file_name = PurePosixPath(file_name.replace(chr(92), "/")).name
    digest = text_value(data, "sha256", 64, required=True).lower()
    size = data.get("size")
    if (
        doc_type not in DocumentType.values or mime_type not in SUPPORTED_TYPES or not file_name or file_name in {".", ".."}
        or not re.fullmatch(r"[0-9a-f]{64}", digest) or type(size) is not int or not 1 <= size <= MAX_UPLOAD_BYTES
    ):
        raise APIError(400, "Supply a supported document type, file name, size, MIME type and SHA-256 checksum.")
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        command_row = command(request, "begin-resumable-upload", {"application": str(application_id), **data})
        if command_row and command_row.resource_id:
            upload = app.upload_sessions.select_for_update().filter(pk=command_row.resource_id).first()
            if upload is None or upload.expires_at <= timezone.now():
                raise APIError(410, "Start a new upload with a new Idempotency-Key.")
            return session_response(upload, 201)
        require_open(app)
        now = timezone.now()
        expired_sessions(app.upload_sessions, now).delete()
        if app.upload_sessions.filter(document__isnull=True, expires_at__gt=now).count() >= 3:
            raise APIError(409, "Complete or cancel an existing upload before creating another one.")
        upload = app.upload_sessions.create(
            doc_type=doc_type, file_name=file_name, mime_type=mime_type, sha256_checksum=digest,
            expected_size=size, expires_at=now + STAGING_LIFETIME,
        )
        complete_command(command_row, upload.pk)
    return session_response(upload, 201)


@csrf_exempt
@require_http_methods(["GET", "DELETE"])
@require_roles(Role.STUDENT)
def upload_session(request, application_id, upload_id):
    if request.method == "GET":
        app = accessible_application(request, application_id)
        upload = upload_row(app, upload_id)
        if upload.expires_at <= timezone.now():
            raise APIError(410, "The upload session expired.")
        return session_response(upload)
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        upload = upload_row(app, upload_id, lock=True)
        if upload.document_id:
            raise APIError(409, "The upload has already been finalized.")
        if LegalHold.objects.filter(student=request.portal_user, institution_id=request.portal_user.tenant_id,
                                    released_at__isnull=True).exists():
            raise APIError(409, "This upload is subject to a retention hold.")
        upload.delete()
    return JsonResponse({"cancelled": True})


@csrf_exempt
@require_http_methods(["PUT"])
@require_roles(Role.STUDENT)
def put_chunk(request, application_id, upload_id, offset):
    if request.content_type != "application/octet-stream":
        raise APIError(415, "Content-Type must be application/octet-stream.")
    content = request.read(CHUNK_SIZE + 1)
    if len(content) > CHUNK_SIZE:
        raise APIError(413, "Each chunk is limited to 256 KiB.")
    checksum = hashlib.sha256(content).hexdigest()
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        upload = upload_row(app, upload_id, lock=True)
        require_open(app, upload)
        if offset < upload.received_size:
            prior = upload.chunks.filter(offset=offset, sha256_checksum=checksum).exists()
            if not prior:
                raise APIError(409, "This offset already has different bytes.")
            return session_response(upload)
        if offset != upload.received_size:
            raise APIError(409, "Resume at the current nextOffset.")
        remaining = upload.expected_size - offset
        if remaining <= 0 or len(content) != min(CHUNK_SIZE, remaining):
            raise APIError(400, "Send exactly one full chunk or the remaining file bytes.")
        upload.chunks.create(offset=offset, content=content, sha256_checksum=checksum)
        upload.received_size += len(content)
        upload.save(update_fields=["received_size"])
    return session_response(upload)


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def finalize_upload(request, application_id, upload_id):
    require_verified_onboarding(request.portal_user, "Complete onboarding verification before uploading application documents.")
    json_object(request, allowed=set(), empty=True)
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        upload = upload_row(app, upload_id, lock=True)
        if upload.document_id:
            return uploaded_response(request, app, upload.document, replayed=True)
        require_open(app, upload)
        if upload.received_size != upload.expected_size:
            raise APIError(409, "Upload all chunks before finalizing.")
        content = b"".join(upload.chunks.values_list("content", flat=True))
        file = SimpleUploadedFile(upload.file_name, content, content_type=upload.mime_type)
        content, mime_type, digest = inspected_upload(file)
        if len(content) != upload.expected_size or digest != upload.sha256_checksum:
            raise APIError(422, "The complete file does not match the declared size and checksum.")
        document, replayed = intake_document(request, app, upload.doc_type, upload.file_name, content, mime_type, digest)
        upload.document = document
        upload.save(update_fields=["document"])
        upload.chunks.all().delete()
        event(request, app, "document.resumable_upload_completed", document_id=str(document.pk), upload_id=str(upload.pk))
    return uploaded_response(request, app, document, replayed=replayed)


@require_GET
@require_roles(*APPLICATION_ROLES)
def document_history(request, application_id):
    app = accessible_application(request, application_id)
    rows = app.documents.order_by("-uploaded_at", "id")
    current = {}
    for pk, doc_type, custom_label in rows.exclude(storage_backend=Document.Storage.LEGACY).values_list("pk", "doc_type", "custom_label"):
        key = (doc_type, (custom_label or "").strip().lower() if doc_type == DocumentType.OTHER_DOCUMENT else "")
        current.setdefault(key, pk)
    internals = request.portal_user.role != Role.STUDENT
    def _is_current(row):
        key = (row.doc_type, (row.custom_label or "").strip().lower() if row.doc_type == DocumentType.OTHER_DOCUMENT else "")
        return current.get(key) == row.pk
    return page(request, rows.prefetch_related("extracted_fields"), lambda row: {
        **row.to_dict(include_internal=internals), "isCurrent": _is_current(row),
    })
