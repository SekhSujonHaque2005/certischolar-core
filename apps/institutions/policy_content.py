"""Immutable circular versions, reviewed translations, and cited draft suggestions."""

import re
from decimal import Decimal

from django.db import transaction
from django.db.models import Max
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.workflow import command, complete_command
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.schemes.models import ScholarshipScheme
from certischolar.api import APIError, json_object, page, text_value

from .models import PolicyCircular
from .operations import audit, institution, require_permission, require_revision, resource

LOCALES = {"en", "hi", "pa"}
APPROVE = "institutions.approve_policy_content"


def circular_rows(request, *, lock=False):
    rows = PolicyCircular.objects.filter(institution=institution(request)).select_related("scheme")
    return rows.select_for_update(of=("self",)) if lock else rows


def circular_data(row, *, include_clauses=True):
    info = {
        "id": str(row.pk), "schemeCode": row.scheme.code, "version": row.version, "title": row.title,
        "reference": row.reference, "sourceLocale": row.source_locale, "status": row.status,
        "updatedAt": row.updated_at.isoformat(),
    }
    if include_clauses:
        info["clauses"] = row.clauses
    return info


def clauses_value(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 40:
        raise APIError(400, "Supply 1 to 40 source clauses.")
    clauses = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"page", "paragraph", "text"}:
            raise APIError(400, "Each clause needs its page, paragraph, and source text.")
        number, paragraph = item["page"], text_value(item, "paragraph", 32, required=True)
        if type(number) is not int or not 1 <= number <= 10_000 or (number, paragraph) in seen:
            raise APIError(400, "Each clause needs a distinct valid page and paragraph.")
        seen.add((number, paragraph))
        clauses.append({"page": number, "paragraph": paragraph, "text": text_value(item, "text", 1200, required=True)})
    return clauses


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def circular_collection(request):
    if request.method == "GET":
        return page(request, circular_rows(request).defer("clauses"), lambda row: circular_data(row, include_clauses=False))
    data = json_object(request, allowed={"scheme_code", "title", "reference", "source_locale", "clauses"})
    scheme_code = text_value(data, "scheme_code", 64, required=True)
    title = text_value(data, "title", 200, required=True)
    reference = text_value(data, "reference", 200, required=True)
    locale = text_value(data, "source_locale", 5, required=True)
    if locale not in LOCALES:
        raise APIError(400, "Choose en, hi, or pa.")
    clauses = clauses_value(data.get("clauses"))
    with transaction.atomic():
        tenant = institution(request)
        scheme = get_object_or_404(ScholarshipScheme.objects.select_for_update(), code=scheme_code, institution=tenant)
        record = command(request, "new-policy-circular", data)
        rows = circular_rows(request).filter(scheme=scheme)
        if record and record.resource_id:
            row = get_object_or_404(rows, pk=record.resource_id)
        else:
            version = (rows.aggregate(maximum=Max("version"))["maximum"] or 0) + 1
            row = PolicyCircular.objects.create(
                institution=tenant, scheme=scheme, version=version, title=title, reference=reference,
                source_locale=locale, clauses=clauses, author=request.portal_user,
            )
            audit(request, "policy.circular_drafted", row.pk, version=version, schemeCode=scheme_code)
            complete_command(record, row.pk)
    return resource(row, circular_data, status=201, location=f"/api/v1/policy/circulars/{row.pk}/")


@require_GET
@require_roles(Role.ADMIN)
def circular_detail(request, circular_id):
    return resource(get_object_or_404(circular_rows(request), pk=circular_id), circular_data)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def circular_transition(request, circular_id):
    actor = request.portal_user
    require_permission(actor, APPROVE)
    body = json_object(request, allowed={"action", "reason"})
    action = text_value(body, "action", 16, required=True)
    reason = text_value(body, "reason", 500, required=True)
    status = PolicyCircular.Status
    with transaction.atomic():
        scheme_id = get_object_or_404(circular_rows(request).only("scheme_id").select_related(None), pk=circular_id).scheme_id
        ScholarshipScheme.objects.select_for_update().get(pk=scheme_id)
        row = get_object_or_404(circular_rows(request, lock=True), pk=circular_id)
        require_revision(request, row)
        if row.author_id == actor.pk:
            raise APIError(403, "An independent policy content reviewer is required.")
        if action == "PUBLISH" and row.status == status.DRAFT:
            existing = circular_rows(request).filter(scheme_id=scheme_id, status=status.PUBLISHED)
            if existing.filter(version__gt=row.version).exists():
                raise APIError(409, "A more recent source version is already published.")
            existing.update(status=status.SUPERSEDED, updated_at=timezone.now())
            row.status = status.PUBLISHED
        elif action == "WITHDRAW" and row.status == status.PUBLISHED:
            row.status = status.WITHDRAWN
        else:
            raise APIError(409, "That circular transition is unavailable.")
        row.approver = actor
        row.save(update_fields=["status", "approver", "updated_at"])
        audit(request, f"policy.circular_{row.status.lower()}", row.pk, reason=reason, version=row.version)
    return resource(row, circular_data)


def translation_data(row):
    return {
        "id": str(row.pk), "circularId": str(row.circular_id), "locale": row.locale,
        "paragraphs": row.paragraphs, "approvedAt": row.approved_at.isoformat() if row.approved_at else None,
        "updatedAt": row.updated_at.isoformat(),
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def translations(request, circular_id):
    if request.method == "GET":
        return page(request, get_object_or_404(circular_rows(request), pk=circular_id).translations.all(), translation_data)
    data = json_object(request, allowed={"locale", "paragraphs"})
    locale = text_value(data, "locale", 5, required=True)
    with transaction.atomic():
        circular = get_object_or_404(circular_rows(request, lock=True), pk=circular_id)
        if locale not in LOCALES - {circular.source_locale}:
            raise APIError(400, "Select a different supported locale.")
        texts = data.get("paragraphs")
        if not isinstance(texts, list) or len(texts) != len(circular.clauses):
            raise APIError(400, "Provide translations in the order of the source clauses.")
        texts = [text_value({"text": value}, "text", 1500, required=True) for value in texts]
        proposal = circular.translations.filter(locale=locale).first()
        if proposal:
            raise APIError(409, "A translation already exists. The reviewer can replace an unapproved draft with PUT.")
        row = circular.translations.create(locale=locale, paragraphs=texts, author=request.portal_user)
        audit(request, "policy.translation_drafted", row.pk, circularId=str(circular.pk), locale=locale)
    return resource(row, translation_data, status=201,
                    location=f"/api/v1/policy/circulars/{circular_id}/translations/{row.pk}/")


@csrf_exempt
@require_http_methods(["GET", "PUT", "POST"])
@require_roles(Role.ADMIN)
def translation_detail(request, circular_id, translation_id):
    if request.method == "GET":
        circular = get_object_or_404(circular_rows(request), pk=circular_id)
        return resource(get_object_or_404(circular.translations, pk=translation_id), translation_data)
    approval = request.method == "POST"
    if approval:
        require_permission(request.portal_user, APPROVE)
    data = json_object(request, allowed={"reason"} if approval else {"paragraphs"})
    with transaction.atomic():
        circular = get_object_or_404(circular_rows(request, lock=True), pk=circular_id)
        row = get_object_or_404(circular.translations.select_for_update(), pk=translation_id)
        require_revision(request, row)
        if row.approved_at:
            raise APIError(409, "An approved translation is immutable.")
        if approval:
            if request.portal_user.pk == row.author_id:
                raise APIError(403, "An independent translation reviewer is required.")
            if circular.status != PolicyCircular.Status.PUBLISHED:
                raise APIError(409, "Approve the source version before the translation.")
            row.approved_at = timezone.now()
            row.approved_by = request.portal_user
            audit(request, "policy.translation_approved", row.pk,
                  reason=text_value(data, "reason", 500, required=True), circularId=str(circular.pk))
        else:
            if row.author_id != request.portal_user.pk:
                raise APIError(403, "The author revises an unapproved translation.")
            texts = data.get("paragraphs")
            if not isinstance(texts, list) or len(texts) != len(circular.clauses):
                raise APIError(400, "Provide translations in the order of the source clauses.")
            row.paragraphs = [text_value({"text": value}, "text", 1500, required=True) for value in texts]
            audit(request, "policy.translation_revised", row.pk, circularId=str(circular.pk))
        row.save(update_fields=["paragraphs", "approved_at", "approved_by", "updated_at"])
    return resource(row, translation_data)


def citation(circular, clause):
    return {
        "circularId": str(circular.pk), "version": circular.version, "reference": circular.reference,
        "schemeCode": circular.scheme.code, "page": clause["page"], "paragraph": clause["paragraph"],
    }


CANDIDATE_PATTERNS = (
    ("percentage", "gte", re.compile(r"\b(?:minimum|at least)\s+(\d{1,3}(?:\.\d{1,2})?)\s*%", re.I), 100),
    ("annual_income", "lte", re.compile(r"\b(?:maximum annual (?:family )?income|income at most)\s*[:=]?\s*(?:INR\s*)?(\d[\d,]{0,11})(?![\d.])", re.I), 2_147_483_647),
)


@require_GET
@require_roles(Role.ADMIN)
def draft_suggestions(request, circular_id):
    circular = get_object_or_404(circular_rows(request), pk=circular_id, status=PolicyCircular.Status.PUBLISHED)
    proposals, unresolved = [], []
    for clause in circular.clauses:
        ref = citation(circular, clause)
        candidates = []
        for field, operator, pattern, upper in CANDIDATE_PATTERNS:
            for match in pattern.finditer(clause["text"]):
                raw = match[1].replace(",", "")
                if Decimal(raw) <= upper:
                    candidates.append({"field": field, "op": operator, "value": raw, "citation": ref, "matchedText": match[0]})
        if candidates:
            proposals.extend(candidates)
        else:
            unresolved.append(ref)
    return JsonResponse({"mode": "RULE_BASED_DRAFT", "requiresReview": True, "candidates": proposals, "unresolved": unresolved})
