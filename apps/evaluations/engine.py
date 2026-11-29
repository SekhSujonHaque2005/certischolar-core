"""Deterministic percentage recomputation and CS-SRS-002 eligibility rule engine."""
from decimal import Decimal, InvalidOperation

from apps.documents.models import DocumentType, ExtractedField
from .models import EvaluationRecord


def _effective_field_value(application, field_names: set[str], doc_types: set[str]) -> str | None:
    fields = ExtractedField.objects.filter(
        document__application=application,
        document__doc_type__in=doc_types,
        field_name__in=field_names,
    ).order_by("-is_corrected", "-confidence")
    first = fields.first()
    if not first:
        return None
    return (first.corrected_value if first.is_corrected else first.extracted_value) or None


def _parse_decimal(raw: str | None) -> Decimal | None:
    if not raw:
        return None
    cleaned = raw.replace("%", "").replace(",", "").strip()
    try:
        return Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None


def _parse_int(raw: str | None) -> int | None:
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    return int(digits) if digits else None


def evaluate_application(application, *, actor=None, trigger: str = EvaluationRecord.Trigger.SUBMISSION) -> EvaluationRecord:
    """Recompute academic percentage/income from verified documents and update rule engine status."""
    scheme = application.scheme

    pct_raw = _effective_field_value(
        application,
        {"percentage", "aggregate_percentage", "marks_percentage"},
        {DocumentType.MARKSHEET_12TH, DocumentType.MARKSHEET_10TH},
    )
    recomputed_pct = _parse_decimal(pct_raw)
    if recomputed_pct is None:
        marks_obtained = _parse_decimal(
            _effective_field_value(application, {"marks_obtained"}, {DocumentType.MARKSHEET_12TH, DocumentType.MARKSHEET_10TH})
        )
        max_marks = _parse_decimal(
            _effective_field_value(application, {"max_marks"}, {DocumentType.MARKSHEET_12TH, DocumentType.MARKSHEET_10TH})
        )
        if marks_obtained is not None and max_marks and max_marks > 0:
            recomputed_pct = ((marks_obtained / max_marks) * Decimal("100")).quantize(Decimal("0.01"))
    if recomputed_pct is None:
        recomputed_pct = application.declared_percentage

    income_raw = _effective_field_value(application, {"annual_income", "family_income"}, {DocumentType.INCOME_CERTIFICATE})
    verified_income = _parse_int(income_raw)
    if verified_income is None:
        verified_income = application.declared_annual_income

    doc_types_present = set(application.documents.values_list("doc_type", flat=True))
    checks = []
    passed_all = True

    if scheme.min_percentage is not None:
        merit_ok = recomputed_pct is not None and recomputed_pct >= scheme.min_percentage
        checks.append(
            {
                "rule": "MIN_PERCENTAGE",
                "required": float(scheme.min_percentage),
                "actual": float(recomputed_pct) if recomputed_pct is not None else None,
                "passed": merit_ok,
            }
        )
        if not merit_ok:
            passed_all = False

    if scheme.max_annual_income is not None:
        income_ok = verified_income is not None and verified_income <= scheme.max_annual_income
        checks.append(
            {
                "rule": "MAX_ANNUAL_INCOME",
                "required_lte": scheme.max_annual_income,
                "actual": verified_income,
                "passed": income_ok,
            }
        )
        if not income_ok:
            passed_all = False

    missing_docs = []
    if scheme.requires_income_cert and DocumentType.INCOME_CERTIFICATE not in doc_types_present:
        missing_docs.append(DocumentType.INCOME_CERTIFICATE)
    if scheme.requires_category_cert and DocumentType.CASTE_CERTIFICATE not in doc_types_present:
        missing_docs.append(DocumentType.CASTE_CERTIFICATE)
    if missing_docs:
        checks.append({"rule": "REQUIRED_DOCUMENTS", "missing": missing_docs, "passed": False})
        result = "REVIEW_REQUIRED" if passed_all else "INELIGIBLE"
    else:
        result = "ELIGIBLE" if passed_all else "INELIGIBLE"

    application.recomputed_percentage = recomputed_pct
    application.rule_engine_result = result
    application.rule_engine_notes = {"checks": checks, "verified_income": verified_income}
    application.save(update_fields=["recomputed_percentage", "rule_engine_result", "rule_engine_notes", "updated_at"])

    return EvaluationRecord.objects.create(
        application=application,
        evaluated_by=actor,
        trigger=trigger,
        recomputed_percentage=recomputed_pct,
        verified_annual_income=verified_income,
        result=result,
        checks_json={"checks": checks},
    )
