"""Profile drafting, test fixtures, and independent release."""

import re

from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.workflow import command, complete_command
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.operations import audit, institution, require_permission, require_revision, resource
from certischolar.api import APIError, json_object, page, text_value

from .models import DocumentProfile, DocumentType
from .profile_rules import definition_for, extraction_patterns, grading_result


def profile_data(profile):
    return {
        "id": str(profile.pk), "documentType": profile.doc_type, "kind": profile.kind, "version": profile.version,
        "sourceReference": profile.source_reference, "definition": profile.definition, "tests": profile.tests,
        "status": profile.status, "updatedAt": profile.updated_at.isoformat(),
    }


def rows_for(request, *, lock=False):
    rows = DocumentProfile.objects.filter(institution=institution(request))
    return rows.select_for_update() if lock else rows


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def profiles(request):
    if request.method == "GET":
        return page(request, rows_for(request), profile_data)
    data = json_object(request, allowed={"document_type", "kind", "definition", "source_reference"})
    doc_type, kind = text_value(data, "document_type", 32, required=True), text_value(data, "kind", 16, required=True)
    reference = text_value(data, "source_reference", 200, required=True)
    if doc_type not in DocumentType.values or kind not in DocumentProfile.Kind.values:
        raise APIError(400, "Choose a supported document type and profile kind.")
    definition = definition_for(doc_type, kind, data.get("definition"))
    with transaction.atomic():
        tenant = institution(request, lock=True)
        pending = command(request, "create-document-profile", data)
        rows = rows_for(request).filter(doc_type=doc_type, kind=kind)
        if pending and pending.resource_id:
            row = get_object_or_404(rows, pk=pending.resource_id)
        else:
            row = DocumentProfile.objects.create(
                institution=tenant, doc_type=doc_type, kind=kind, definition=definition,
                source_reference=reference, version=(rows.aggregate(maximum=Max("version"))["maximum"] or 0) + 1,
                author=request.portal_user,
            )
            audit(request, "document.profile_drafted", row.pk, documentType=doc_type, profileKind=kind)
            complete_command(pending, row.pk)
    return resource(row, profile_data, status=201, location=f"/api/v1/admin/document-profiles/{row.pk}/")


@require_GET
@require_roles(Role.ADMIN)
def profile_detail(request, profile_id):
    return resource(get_object_or_404(rows_for(request), pk=profile_id), profile_data)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def profile_test(request, profile_id):
    data = json_object(request, allowed={"fixtures"})
    fixtures = data.get("fixtures")
    if not isinstance(fixtures, list) or not 2 <= len(fixtures) <= 10:
        raise APIError(400, "Provide between 2 and 10 test fixtures.")
    with transaction.atomic():
        row = get_object_or_404(rows_for(request, lock=True), pk=profile_id)
        require_revision(request, row)
        if row.status not in {DocumentProfile.Status.DRAFT, DocumentProfile.Status.TESTED}:
            raise APIError(409, "Published or superseded profiles are immutable.")
        results = [fixture_result(row, fixture, index) for index, fixture in enumerate(fixtures, 1)]
        row.tests = results
        row.status = DocumentProfile.Status.TESTED if all(item["passed"] for item in results) else DocumentProfile.Status.DRAFT
        row.save(update_fields=["tests", "status", "updated_at"])
        audit(request, "document.profile_tested", row.pk, passed=row.status == DocumentProfile.Status.TESTED)
    return resource(row, profile_data)


def fixture_result(profile, fixture, index):
    if not isinstance(fixture, dict) or set(fixture) != {"input", "expected"}:
        raise APIError(400, "Each fixture needs an input and its expected result.")
    inputs, expected = fixture["input"], fixture["expected"]
    if profile.kind == DocumentProfile.Kind.EXTRACTION:
        if not isinstance(inputs, str) or len(inputs) > 4000 or not isinstance(expected, dict) or set(expected) - set(profile.definition):
            raise APIError(400, "Use a synthetic text input and expected fields from the profile.")
        actual = {}
        for field, pattern in extraction_patterns(profile.definition).items():
            values = {match[1].replace(",", "") for match in re.finditer(pattern, inputs, re.IGNORECASE)}
            if len(values) == 1:
                actual[field] = values.pop()
    else:
        if not isinstance(inputs, dict) or (expected is not None and not isinstance(expected, str)):
            raise APIError(400, "Use a reviewed input field object and a decimal-string expected score or null.")
        score = grading_result(profile.definition, inputs)
        actual = str(score) if score is not None else None
    return {"fixture": index, "passed": actual == expected}


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def profile_publish(request, profile_id):
    actor = request.portal_user
    require_permission(actor, "documents.publish_document_profile")
    body = json_object(request, allowed={"reason"})
    reason = text_value(body, "reason", 500, required=True)
    with transaction.atomic():
        institution(request, lock=True)
        rows = rows_for(request, lock=True)
        row = get_object_or_404(rows, pk=profile_id)
        require_revision(request, row)
        if row.author_id == actor.pk:
            raise APIError(403, "Profile publishing requires an independent reviewer.")
        if row.status != DocumentProfile.Status.TESTED:
            raise APIError(409, "Only a passing tested profile can be published.")
        previous = rows.filter(doc_type=row.doc_type, kind=row.kind, status=DocumentProfile.Status.PUBLISHED)
        if previous.filter(version__gt=row.version).exists():
            raise APIError(409, "A newer approved profile is already active.")
        previous.update(status=DocumentProfile.Status.SUPERSEDED, updated_at=timezone.now())
        row.status, row.approver = DocumentProfile.Status.PUBLISHED, actor
        row.save(update_fields=["status", "approver", "updated_at"])
        audit(request, "document.profile_published", row.pk, reason=reason)
    return resource(row, profile_data)
