"""Deterministic extraction and grading primitives shared by fixtures and jobs."""

import re
from decimal import Decimal, InvalidOperation

from certischolar.api import APIError

from .models import DocumentProfile, DocumentType

MARKSHEETS = {DocumentType.MARKSHEET_10TH, DocumentType.MARKSHEET_12TH}
NUMERIC_FIELDS = {
    **{doc_type: {"percentage", "marks_obtained", "max_marks", "grade_points"} for doc_type in MARKSHEETS},
    DocumentType.INCOME_CERTIFICATE: {"annual_income"},
}
VALID_LABEL = re.compile(r"[^\x00\r\n]{1,60}")


def decimal_value(raw, maximum):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,4})?", raw):
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    return value if value <= maximum else None


def definition_for(doc_type, kind, data):
    if not isinstance(data, dict):
        raise APIError(400, "Provide a document profile definition.")
    if kind == DocumentProfile.Kind.EXTRACTION:
        permitted = NUMERIC_FIELDS.get(doc_type, set())
        if not data or not set(data) <= permitted:
            raise APIError(400, "Select a supported numeric field for the document type.")
        for labels in data.values():
            if not isinstance(labels, list) or not 1 <= len(labels) <= 6 or any(
                not isinstance(label, str) or not VALID_LABEL.fullmatch(label) or label.strip() != label for label in labels
            ):
                raise APIError(400, "Each field requires 1 to 6 literal label aliases.")
        return {key: sorted(set(labels)) for key, labels in data.items()}
    if kind != DocumentProfile.Kind.GRADING or doc_type not in MARKSHEETS:
        raise APIError(400, "A grading profile requires a supported marksheet.")
    basis = data.get("basis")
    if basis in ("PERCENTAGE", "MARKS_RATIO") and set(data) == {"basis"}:
        return {"basis": basis}
    if basis == "POINTS_SCALE" and set(data) == {"basis", "max_grade", "multiplier"}:
        maximum = decimal_value(data["max_grade"], 100)
        factor = decimal_value(data["multiplier"], 100)
        if maximum and factor and maximum * factor <= 100:
            return {"basis": basis, "max_grade": str(maximum), "multiplier": str(factor)}
    raise APIError(400, "Use PERCENTAGE, MARKS_RATIO, or POINTS_SCALE with a bounded grade and multiplier.")


def extraction_patterns(definition):
    return {
        field: r"(?<!\w)(?:" + "|".join(re.escape(label) for label in labels) +
        r")(?!\w)(?:\s*[:=])?\s*(?:INR\s*|Rs\.?\s*|₹\s*)?([0-9][0-9,]{0,11}(?:\.[0-9]{1,4})?)(?![0-9,.])"
        for field, labels in definition.items()
    }


def grading_result(definition, inputs):
    basis = definition["basis"]
    if basis == "PERCENTAGE":
        score = decimal_value(inputs.get("percentage"), 100)
    elif basis == "MARKS_RATIO":
        obtained = decimal_value(inputs.get("marks_obtained"), 100_000)
        total = decimal_value(inputs.get("max_marks"), 100_000)
        score = obtained / total * 100 if obtained is not None and total and obtained <= total else None
    else:
        points = decimal_value(inputs.get("grade_points"), Decimal(definition["max_grade"]))
        score = points * Decimal(definition["multiplier"]) if points is not None else None
    return score.quantize(Decimal("0.01")) if score is not None else None


def snapshot(profile):
    return {"id": str(profile.pk), "version": profile.version, "definition": profile.definition,
            "sourceReference": profile.source_reference}


def published_profile(tenant, doc_type, kind):
    row = DocumentProfile.objects.filter(
        institution_id=tenant, doc_type=doc_type, kind=kind, status=DocumentProfile.Status.PUBLISHED,
    ).first()
    return snapshot(row) if row else {}


def published_grading(tenant):
    return {
        row.doc_type: snapshot(row) for row in DocumentProfile.objects.filter(
            institution_id=tenant, kind=DocumentProfile.Kind.GRADING, status=DocumentProfile.Status.PUBLISHED,
        )
    }
