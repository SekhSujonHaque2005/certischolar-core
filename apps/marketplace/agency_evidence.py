"""Private, scanned authority uploads bound to an agency."""

from pathlib import PurePosixPath

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from apps.documents.models import Document
from apps.documents.scanning import scan_upload
from apps.documents.storage import checked_content, inspected_upload, read_private_object, store_private_object
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.operations import audit
from certischolar.api import APIError, page, text_value

from .agencies import agency_rows
from .models import AgencyEvidence, PublisherAgency


def uploaded_data(row):
    return {
        "id": str(row.pk), "kind": row.kind, "fileName": row.file_name, "fileSize": row.file_size,
        "mimeType": row.mime_type, "sha256": row.sha256_checksum, "createdAt": row.created_at.isoformat(),
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.AGENCY, Role.ADMIN)
def agency_evidence(request, agency_id):
    if request.method == "GET":
        agency = get_object_or_404(agency_rows(request), pk=agency_id)
        return page(request, agency.evidence.defer("local_content"), uploaded_data)
    if request.portal_user.role != Role.AGENCY:
        raise APIError(403, "Only the agency representative can upload evidence.")
    if request.content_type != "multipart/form-data":
        raise APIError(415, "Content-Type must be multipart/form-data.")
    get_object_or_404(agency_rows(request), pk=agency_id)
    kind = text_value(request.POST, "kind", 16, required=True)
    file = request.FILES.get("file")
    if kind not in AgencyEvidence.Kind.values or not file:
        raise APIError(400, "Choose an authority evidence kind and attach the file.")
    data, mime, digest = inspected_upload(file)
    name = PurePosixPath(file.name.replace(chr(92), "/")).name[:200] or "evidence"
    with transaction.atomic():
        agency = get_object_or_404(agency_rows(request, lock=True), pk=agency_id)
        if agency.status == PublisherAgency.Status.SUSPENDED:
            raise APIError(409, "Resolve the agency suspension before adding evidence.")
        if same := agency.evidence.defer("local_content").filter(kind=kind, sha256_checksum=digest).first():
            return JsonResponse(uploaded_data(same))
        if agency.evidence.count() >= 30:
            raise APIError(409, "The agency evidence storage limit was reached.")
        scan_upload(data)
        record = AgencyEvidence(
            agency=agency, kind=kind, file_name=name, file_size=len(data), mime_type=mime, sha256_checksum=digest,
            storage_key=f"documents/agencies/{agency.pk}/{kind}/{digest}", storage_backend=settings.DOCUMENT_STORAGE,
        )
        if record.storage_backend == Document.Storage.DATABASE and (settings.DEBUG or settings.TESTING):
            record.local_content = data
        else:
            record.storage_version = store_private_object(record, data)
        record.save(force_insert=True)
        audit(request, "agency.evidence_uploaded", record.pk, agencyId=str(agency.pk), kindOfEvidence=kind)
    return JsonResponse(uploaded_data(record), status=201)


@require_GET
@require_roles(Role.AGENCY, Role.ADMIN)
def agency_evidence_download(request, agency_id, evidence_id):
    agency = get_object_or_404(agency_rows(request), pk=agency_id)
    row = get_object_or_404(agency.evidence.all(), pk=evidence_id)
    if row.storage_backend == Document.Storage.DATABASE and (settings.DEBUG or settings.TESTING):
        data = checked_content(row, bytes(row.local_content or b""))
    else:
        data = read_private_object(row)
    audit(request, "agency.evidence_downloaded", row.pk, agencyId=str(agency.pk))
    return HttpResponse(data, content_type="application/octet-stream", headers={
        "Content-Disposition": content_disposition_header(True, row.file_name),
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })
