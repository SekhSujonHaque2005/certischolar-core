"""Independent review and effective-dated release of scheme changes."""

from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.workflow import command, complete_command
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.schemes.models import ScholarshipScheme
from apps.schemes.validators import (
    normalize_custom_steps, normalize_required_documents, normalize_string_list,
    validate_optional_email, validate_scheme_image_url,
)
from certischolar.api import APIError, json_object, page, text_value

from .models import AcademicCycle, SchemeChange
from .operations import check_revision, date_value, institution, record_event, require_permission, resource
from .views import slug

TEXT_FIELDS = {
    "title": 200, "publisher": 160, "category": 100, "education_level": 100, "location": 120,
    "benefit_summary": 160, "description": 5000,
}
DEFINITION_FIELDS = {*TEXT_FIELDS, "academic_cycle", "quota_seats", "deadline", "is_active"}
OPTIONAL_TEXT_FIELDS = {"publisher_type": 80, "trust_label": 120, "disbursement_schedule": 200}
PERCENTAGE_FIELDS = ("benefit_percentage", "min_percentage")
CERTIFICATE_FIELDS = ("requires_income_cert", "requires_category_cert", "is_renewable")
JSON_LIST_FIELDS = {
    "image_url", "required_documents", "min_documents_required",
    "selection_stages", "target_audience", "contact_email", "custom_steps",
}
OPTIONAL_FIELDS = {
    *OPTIONAL_TEXT_FIELDS, *PERCENTAGE_FIELDS, *CERTIFICATE_FIELDS,
    *JSON_LIST_FIELDS, "max_annual_income", "tags",
}
APPROVAL = "institutions.approve_scheme_changes"


def change_data(row):
    return {
        "id": str(row.pk), "schemeCode": row.target_code, "effectiveOn": row.effective_on.isoformat(),
        "definition": row.definition, "status": row.status, "authorId": str(row.created_by_id),
        "approverId": str(row.approved_by_id) if row.approved_by_id else None,
        "updatedAt": row.updated_at.isoformat(),
    }


def normalized_definition(data, tenant):
    if not isinstance(data, dict) or not DEFINITION_FIELDS <= data.keys() <= DEFINITION_FIELDS | OPTIONAL_FIELDS:
        raise APIError(400, "Supply the complete scheme definition.")
    values = {key: text_value(data, key, bound, required=True) for key, bound in TEXT_FIELDS.items()}
    cycle_code = slug(data, "academic_cycle", 32)
    cycle = AcademicCycle.objects.filter(institution=tenant, code=cycle_code).first()
    if cycle is None:
        raise APIError(404, "Select an academic cycle from this institution.")
    deadline = date_value(data["deadline"], "deadline")
    if not cycle.starts_on <= deadline <= cycle.ends_on:
        raise APIError(400, "The deadline must fall inside the configured academic cycle.")
    seats = data["quota_seats"]
    if type(seats) is not int or not 1 <= seats <= 100_000 or type(data["is_active"]) is not bool:
        raise APIError(400, "Specify between 1 and 100000 seats and a boolean is_active.")
    for key, bound in OPTIONAL_TEXT_FIELDS.items():
        if key in data:
            values[key] = text_value(data, key, bound, required=key != "disbursement_schedule")
    for key in PERCENTAGE_FIELDS:
        if key in data:
            values[key] = normalized_percentage(data[key], key)
    for key in CERTIFICATE_FIELDS:
        if key in data:
            if type(data[key]) is not bool:
                raise APIError(400, f"{key} must be a boolean.")
            values[key] = data[key]
    if "max_annual_income" in data:
        income = data["max_annual_income"]
        if income is not None and (type(income) is not int or not 0 <= income <= 2_147_483_647):
            raise APIError(400, "Enter a maximum annual income in whole rupees.")
        values["max_annual_income"] = income
    if "tags" in data:
        tags = data["tags"]
        if not isinstance(tags, list) or len(tags) > 16:
            raise APIError(400, "Enter at most 16 tags.")
        values["tags"] = list(dict.fromkeys(text_value({"tag": tag}, "tag", 40, required=True) for tag in tags))
    if "image_url" in data:
        values["image_url"] = validate_scheme_image_url(data["image_url"])
    if "contact_email" in data:
        values["contact_email"] = validate_optional_email(data["contact_email"])
    if "selection_stages" in data:
        values["selection_stages"] = normalize_string_list(data["selection_stages"], field="selection_stages", max_items=10, item_limit=140)
    if "target_audience" in data:
        values["target_audience"] = normalize_string_list(data["target_audience"], field="target_audience", max_items=10, item_limit=140)
    if "required_documents" in data:
        docs = normalize_required_documents(data["required_documents"])
        values["required_documents"] = docs
        # Keep boolean flags synchronized with structured required documents cleanly.
        if any(d["docType"] == "INCOME_CERTIFICATE" and d["required"] for d in docs):
            values["requires_income_cert"] = True
        if any(d["docType"] == "CASTE_CERTIFICATE" and d["required"] for d in docs):
            values["requires_category_cert"] = True
    if "min_documents_required" in data:
        min_docs = data["min_documents_required"]
        if min_docs is not None and (type(min_docs) is not int or not 0 <= min_docs <= 20):
            raise APIError(400, "min_documents_required must be an integer between 0 and 20.")
        values["min_documents_required"] = min_docs
    if "custom_steps" in data:
        values["custom_steps"] = normalize_custom_steps(data["custom_steps"])
    return {**values, "academic_cycle": cycle.code, "deadline": deadline.isoformat(), "quota_seats": seats,
            "is_active": data["is_active"]}


def normalized_percentage(value, field):
    if value is None:
        return None
    try:
        percentage = Decimal(str(value))
        if percentage.is_finite() and 0 <= percentage <= 100 and percentage == percentage.quantize(Decimal("0.01")):
            return format(percentage, ".2f")
    except InvalidOperation:
        pass
    raise APIError(400, f"{field} must be between 0 and 100 with up to two decimal places.")


def propose_change(tenant, actor, request_id, code, on, definition, expected_revision):
    values = normalized_definition(definition, tenant)
    if values["is_active"] and on > date_value(values["deadline"], "deadline"):
        raise APIError(400, "An activation cannot take effect after the deadline.")
    current = ScholarshipScheme.objects.select_for_update().filter(code=code).first()
    if current and current.institution_id != tenant.pk:
        raise APIError(409, "This scheme code is already in use.")
    if current:
        check_revision(expected_revision, current)
    elif expected_revision:
        raise APIError(412, "This scheme changed. Open the latest version and retry.")
    row = SchemeChange.objects.create(
        institution=tenant, target_code=code, definition=values, effective_on=on,
        base_revision=current.updated_at if current else None, created_by=actor,
    )
    record_event(actor, request_id, "scheme.change_proposed", row.pk, schemeCode=code, effectiveOn=on.isoformat())
    return row


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def scheme_changes(request):
    if request.method == "GET":
        return page(request, SchemeChange.objects.filter(institution=institution(request)), change_data)
    data = json_object(request, allowed={"scheme_code", "definition", "effective_on"})
    code = slug(data, "scheme_code", 64)
    on = date_value(data.get("effective_on"), "effective_on")
    with transaction.atomic():
        tenant = institution(request, lock=True)
        record = command(request, "create-scheme-change", data)
        if record and record.resource_id:
            row = get_object_or_404(SchemeChange, institution=tenant, pk=record.resource_id)
        else:
            row = propose_change(
                tenant, request.portal_user, request.request_id, code, on, data.get("definition"),
                request.headers.get("If-Match"),
            )
            complete_command(record, row.pk)
    return resource(row, change_data, status=201, location=f"/api/v1/admin/scheme-changes/{row.pk}/")


@require_GET
@require_roles(Role.ADMIN)
def managed_schemes(request):
    rows = ScholarshipScheme.objects.filter(institution=institution(request)).select_related("sponsor_trust")
    return page(request, rows.order_by("deadline", "code"), managed_data)


@require_GET
@require_roles(Role.ADMIN)
def managed_scheme(request, code):
    row = get_object_or_404(ScholarshipScheme.objects.select_related("sponsor_trust"),
                            institution=institution(request), code=code)
    return resource(row, managed_data)


def managed_data(row):
    return {**row.to_dict(), "isActive": row.is_active, "updatedAt": row.updated_at.isoformat()}


@require_GET
@require_roles(Role.ADMIN)
def scheme_change(request, change_id):
    return resource(get_object_or_404(SchemeChange, institution=institution(request), pk=change_id), change_data)


def ensure_default_scheme_policy(scheme, actor, tenant_id):
    from apps.documents.workflow import capture_policy
    from apps.evaluations.models import SchemePolicy
    from apps.evaluations.policy import validate_definition

    if SchemePolicy.objects.filter(tenant_id=tenant_id, scheme=scheme, status=SchemePolicy.Status.PUBLISHED).exists():
        return
    min_pct = format((scheme.min_percentage or Decimal("0")).normalize(), "f")
    eligibility = {"field": "percentage", "op": "gte", "value": min_pct}
    if scheme.max_annual_income:
        eligibility = {
            "all": [
                eligibility,
                {"field": "annual_income", "op": "lte", "value": str(int(scheme.max_annual_income))},
            ]
        }
    raw_def = {
        "eligibility": eligibility,
        "merit": {"percentage": 100},
        "tie_break": ["percentage", "submitted_at"],
        "quota": {"GENERAL": max(1, int(scheme.quota_seats or 100))},
        "quorum": 2,
        "appeal_days": 14,
    }
    definition = validate_definition(raw_def, max(1, int(scheme.quota_seats or 100)))
    snapshot = capture_policy(scheme, tenant_id=tenant_id, include_published=False)
    snapshot.pop("version", None)
    now = timezone.now()
    last_ver = (
        SchemePolicy.objects.filter(tenant_id=tenant_id, scheme=scheme)
        .order_by("-version")
        .values_list("version", flat=True)
        .first()
        or 0
    )
    SchemePolicy.objects.create(
        tenant_id=tenant_id,
        scheme=scheme,
        version=last_ver + 1,
        source_reference=f"Scheme Launch Auto-Policy ({scheme.code})",
        definition=definition,
        scheme_snapshot=snapshot,
        status=SchemePolicy.Status.PUBLISHED,
        created_by=actor,
        approved_by=actor,
        published_by=actor,
        approval_reason="Default institutional policy synchronized on scheme release.",
        approved_at=now,
        published_at=now,
    )


def apply_release(tenant, row, actor):
    if row.effective_on > timezone.localdate():
        raise APIError(409, "The approved change is not effective yet.")
    values = normalized_definition(row.definition, tenant)
    values["deadline"] = date_value(values["deadline"], "deadline")
    for field in PERCENTAGE_FIELDS:
        if field in values and values[field] is not None:
            values[field] = Decimal(values[field])
    current = ScholarshipScheme.objects.select_for_update().filter(code=row.target_code).first()
    if current is None:
        if row.base_revision is not None:
            raise APIError(409, "The scheme changed before release.")
        try:
            with transaction.atomic():
                created = ScholarshipScheme.objects.create(code=row.target_code, institution=tenant, **values)
                ensure_default_scheme_policy(created, actor, tenant.pk)
        except IntegrityError:
            raise APIError(409, "This scheme code is already in use.") from None
        return
    if current.institution_id != tenant.pk or current.updated_at != row.base_revision:
        raise APIError(409, "The scheme changed before release. Review a new proposal.")
    if current.applications.filter(submitted_at__isnull=False).exists() and (
        current.academic_cycle != values["academic_cycle"] or current.quota_seats != values["quota_seats"]
        or current.benefit_summary != values["benefit_summary"]
    ):
        raise APIError(409, "Use a new scheme code when rolling over a cycle with submissions.")
    for key, value in values.items():
        setattr(current, key, value)
    current.save(update_fields=[*values, "updated_at"])
    ensure_default_scheme_policy(current, actor, tenant.pk)


def transition_proposal(tenant, actor, request_id, row, action, reason, expected_revision):
    require_permission(actor, APPROVAL)
    check_revision(expected_revision, row)
    if actor.pk == row.created_by_id and not getattr(settings, "SCHEME_SELF_APPROVAL_ALLOWED", False):
        raise APIError(403, "An independent approver is required.")
    if action == "APPLY":
        if row.status != SchemeChange.Status.APPROVED or row.approved_by_id != actor.pk:
            raise APIError(409, "The approving officer must release an approved proposal.")
        apply_release(tenant, row, actor)
        row.status = SchemeChange.Status.APPLIED
    else:
        if row.status != SchemeChange.Status.PROPOSED:
            raise APIError(409, "Only a proposed change can be decided.")
        row.status = SchemeChange.Status.APPROVED if action == "APPROVE" else SchemeChange.Status.REJECTED
        if action == "APPROVE":
            row.approved_by = actor
    row.save(update_fields=["status", "approved_by", "updated_at"])
    record_event(actor, request_id, f"scheme.change_{row.status.lower()}", row.pk, reason=reason, schemeCode=row.target_code)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def scheme_change_transition(request, change_id):
    actor = request.portal_user
    require_permission(actor, APPROVAL)
    data = json_object(request, allowed={"action", "reason"})
    action = text_value(data, "action", 16, required=True)
    reason = text_value(data, "reason", 500, required=True)
    if action not in {"APPROVE", "REJECT", "APPLY"}:
        raise APIError(400, "Choose APPROVE, REJECT, or APPLY.")
    with transaction.atomic():
        tenant = institution(request, lock=True)
        row = get_object_or_404(SchemeChange.objects.select_for_update(), institution=tenant, pk=change_id)
        pending = command(request, "scheme-change-transition", {"id": str(change_id), **data})
        if pending and pending.resource_id:
            return resource(row, change_data)
        transition_proposal(tenant, actor, request.request_id, row, action, reason, request.headers.get("If-Match"))
        complete_command(pending, row.pk)
    return resource(row, change_data)
