"""Deterministic recommendations based on documented, reviewed inputs."""

from decimal import Decimal, InvalidOperation

from apps.documents.models import Document, DocumentType, ExtractedField
from apps.documents.profile_rules import grading_result

from .models import EvaluationRecord
from .policy import evaluate_rules

EVALUATOR_VERSION = "rules-v1"


def _reviewed_fields(application):
    latest = {}
    for document in application.documents.exclude(storage_backend=Document.Storage.LEGACY):
        custom_key = (document.custom_label or "").strip().lower() if document.doc_type == DocumentType.OTHER_DOCUMENT else ""
        latest.setdefault((document.doc_type, custom_key), document.id)
    doc_types_present = {dtype for (dtype, _) in latest}
    values, sources = {}, []
    fields = ExtractedField.objects.filter(
        document_id__in=latest.values(), is_corrected=True,
    ).select_related("document").order_by("-updated_at", "id")
    for field in fields:
        key = (field.document.doc_type, field.field_name)
        if key in values:
            continue
        values[key] = field.corrected_value
        sources.append({
            "fieldId": str(field.id), "field": field.field_name, "documentType": field.document.doc_type,
            "documentId": str(field.document_id), "checksum": field.document.sha256_checksum,
            "reviewedAt": field.updated_at.isoformat(),
        })
    return doc_types_present, values, sources


def _decimal(raw, maximum):
    if not raw:
        return None
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() and 0 <= value <= maximum else None


def _annual_income(raw):
    if not raw:
        return None
    value = _decimal(raw, 2_147_483_647)
    return int(value) if value is not None and value == value.to_integral_value() else None


def _percentage(fields, profiles=None):
    for doc_type in (DocumentType.MARKSHEET_12TH, DocumentType.MARKSHEET_10TH):
        if profiles and doc_type in profiles:
            reviewed = {field: value for (kind, field), value in fields.items() if kind == doc_type}
            if reviewed:
                return grading_result(profiles[doc_type]["definition"], reviewed)
            continue
        obtained = _decimal(fields.get((doc_type, "marks_obtained")), 100_000)
        possible = _decimal(fields.get((doc_type, "max_marks")), 100_000)
        if obtained is not None or possible is not None:
            if obtained is None or not possible or obtained > possible:
                return None
            return (obtained / possible * 100).quantize(Decimal("0.01"))
        reviewed = _decimal(fields.get((doc_type, "percentage")), 100)
        if reviewed is not None:
            return reviewed.quantize(Decimal("0.01"))
    return None


def evaluate_application(application, *, actor=None, trigger=EvaluationRecord.Trigger.SUBMISSION):
    policy = application.policy_snapshot
    documents, fields, sources = _reviewed_fields(application)
    percentage = _percentage(fields, policy.get("grading_profiles"))
    income = _annual_income(fields.get((DocumentType.INCOME_CERTIFICATE, "annual_income")))
    inputs = {"percentage": str(percentage) if percentage is not None else None, "annual_income": income}
    category = fields.get((DocumentType.CASTE_CERTIFICATE, "category_code"), "").strip()
    inputs["category_code"] = category.upper() or None
    if "governed_policy" in policy:
        result, tree = evaluate_rules(policy["governed_policy"], inputs)
        return _record(application, actor, trigger, percentage, income, result, [tree], {
            "inputs": inputs, "provenance": sources, "policy": policy, "evaluator": EVALUATOR_VERSION,
        })

    result, checks = _legacy_result(policy, documents, fields, percentage, income)
    return _record(application, actor, trigger, percentage, income, result, checks, {})


def _legacy_result(policy, documents, fields, percentage, income):
    checks = []
    incomplete = not bool(policy)

    requirements = (
        ("MIN_PERCENTAGE", _decimal(policy.get("minimum_percentage"), 100), percentage, lambda actual, required: actual >= required),
        ("MAX_ANNUAL_INCOME", policy.get("maximum_income"), income, lambda actual, required: actual <= required),
    )
    for rule, threshold, measured, accepts in requirements:
        if threshold is None:
            continue
        passed = None if measured is None else accepts(measured, threshold)
        incomplete |= measured is None
        checks.append({
            "rule": rule, "threshold": float(threshold), "actual": None if measured is None else float(measured),
            "passed": passed, "evidence": "human_review" if measured is not None else "pending_review",
        })

    missing = []
    if policy.get("requires_income_cert") and (DocumentType.INCOME_CERTIFICATE not in documents or income is None):
        missing.append(DocumentType.INCOME_CERTIFICATE)
    if policy.get("requires_category_cert") and not fields.get((DocumentType.CASTE_CERTIFICATE, "category_code")):
        missing.append(DocumentType.CASTE_CERTIFICATE)
    if missing:
        checks.append({"rule": "REQUIRED_REVIEWED_EVIDENCE", "missing": missing, "passed": False})

    if incomplete or missing:
        result = "REVIEW_REQUIRED"
    else:
        result = "ELIGIBLE" if all(row["passed"] for row in checks) else "INELIGIBLE"
    return result, checks


def _record(application, actor, trigger, percentage, income, result, checks, snapshot):
    policy = application.policy_snapshot
    differences = []
    for name, declared, reviewed in (
        ("percentage", application.declared_percentage, percentage),
        ("annual_income", application.declared_annual_income, income),
    ):
        if declared is not None and reviewed is not None and declared != reviewed:
            differences.append({"field": name, "declared": str(declared), "reviewed": str(reviewed)})
    application.recomputed_percentage = percentage
    application.rule_engine_result = result
    application.rule_engine_notes = {
        "checks": checks, "reviewed_income": income, "policy_version": policy.get("version"),
        "reportedDifferences": differences,
    }
    application.save(update_fields=["recomputed_percentage", "rule_engine_result", "rule_engine_notes", "updated_at"])
    return EvaluationRecord.objects.create(
        application=application, evaluated_by=actor, trigger=trigger,
        recomputed_percentage=percentage, verified_annual_income=income,
        result=result, checks_json={"checks": checks, "policy_version": policy.get("version")},
        input_snapshot=snapshot,
    )
