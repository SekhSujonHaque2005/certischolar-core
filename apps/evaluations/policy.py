"""Bounded, deterministic scholarship policy evaluation."""

import re
from decimal import Decimal, InvalidOperation

from certischolar.api import APIError

NUMERIC_LIMITS = {"percentage": Decimal("100"), "annual_income": Decimal("2147483647")}
FIELDS = {*NUMERIC_LIMITS, "category_code"}
OUTCOMES = {"ELIGIBLE", "INELIGIBLE", "REVIEW_REQUIRED"}


def number(value, field):
    if type(value) not in (str, int) or len(str(value)) > 24:
        raise APIError(400, f"{field} must be an exact decimal string or integer.")
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", str(value), flags=re.ASCII):
        raise APIError(400, f"{field} must be non-negative with up to two decimal places.")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise APIError(400, f"{field} must be a decimal.") from None
    if result > NUMERIC_LIMITS[field] or (field == "annual_income" and result != result.to_integral_value()):
        raise APIError(400, f"{field} is outside the accepted range.")
    return format(result.normalize(), "f")


def category(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise APIError(400, "Category codes must contain 1 to 64 letters, digits, underscores or hyphens.")
    return value.upper()


def rule_definition(node, depth=0, remaining=None):
    if remaining is None:
        remaining = [40]
    remaining[0] -= 1
    if remaining[0] < 0:
        raise APIError(400, "An eligibility rule tree may contain at most 40 groups and conditions.")
    if not isinstance(node, dict) or depth > 4:
        raise APIError(400, "Eligibility groups may be nested to four levels.")
    if set(node) in ({"all"}, {"any"}):
        key, children = next(iter(node.items()))
        if not isinstance(children, list) or not 1 <= len(children) <= 6:
            raise APIError(400, "Each eligibility group must contain 1 to 6 conditions.")
        return {key: [rule_definition(child, depth + 1, remaining) for child in children]}
    if set(node) != {"field", "op", "value"}:
        raise APIError(400, "Each eligibility condition needs field, op and value.")
    field, op, value = node["field"], node["op"], node["value"]
    if not isinstance(field, str) or field not in FIELDS:
        raise APIError(400, "Unsupported eligibility field.")
    if field == "category_code":
        if op != "eq":
            raise APIError(400, "Category conditions support the eq operator.")
        value = category(value)
    else:
        if op not in ("gte", "lte", "eq"):
            raise APIError(400, "Numeric conditions support gte, lte and eq.")
        value = number(value, field)
    return {"field": field, "op": op, "value": value}


def validate_definition(data, max_seats):
    required = {"eligibility", "merit", "tie_break", "quota", "quorum", "appeal_days"}
    if not isinstance(data, dict) or set(data) - {"income_scale", "unresolved"} != required:
        raise APIError(400, "Provide eligibility, merit, tie_break, quota, quorum and appeal_days.")
    merit = data["merit"]
    if not isinstance(merit, dict) or not merit or not set(merit) <= set(NUMERIC_LIMITS):
        raise APIError(400, "Merit requires weights for percentage or annual_income.")
    if any(type(weight) is not int or not 1 <= weight <= 100 for weight in merit.values()) or sum(merit.values()) != 100:
        raise APIError(400, "Merit weights must be positive integers totaling 100.")
    ties = data["tie_break"]
    if (
        not isinstance(ties, list) or any(item not in ("percentage", "annual_income", "submitted_at") for item in ties)
        or len(ties) != len(set(ties))
    ):
        raise APIError(400, "Tie-break fields may include percentage, annual_income and submitted_at once each.")
    quota = data["quota"]
    if not isinstance(quota, dict) or not 1 <= len(quota) <= 16 or "GENERAL" not in quota:
        raise APIError(400, "Quota must define GENERAL and up to 15 additional category buckets.")
    buckets = {category(code): seats for code, seats in quota.items()}
    if (
        len(buckets) != len(quota)
        or any(type(seats) is not int or not 0 <= seats <= max_seats for seats in buckets.values())
        or not 0 < sum(buckets.values()) <= max_seats
    ):
        raise APIError(400, "Quota seats must fit within the scheme cap and use distinct category codes.")
    quorum, appeal_days = data["quorum"], data["appeal_days"]
    if type(quorum) is not int or not 2 <= quorum <= 20:
        raise APIError(400, "Quorum must be between 2 and 20.")
    if type(appeal_days) is not int or not 0 <= appeal_days <= 90:
        raise APIError(400, "Appeal days must be between 0 and 90.")
    if ("annual_income" in merit) != ("income_scale" in data):
        raise APIError(400, "Specify income_scale exactly when annual income contributes to merit.")
    unresolved = data.get("unresolved", "HOLD")
    if unresolved not in ("HOLD", "EXCLUDE"):
        raise APIError(400, "unresolved must be HOLD or EXCLUDE.")
    definition = {
        "eligibility": rule_definition(data["eligibility"]), "merit": merit, "tie_break": ties,
        "quota": buckets, "quorum": quorum, "appeal_days": appeal_days, "unresolved": unresolved,
    }
    if "income_scale" in data:
        ceiling = number(data["income_scale"], "annual_income")
        if ceiling == "0":
            raise APIError(400, "income_scale must be positive.")
        definition["income_scale"] = ceiling
    return definition


def eligibility(rule, inputs):
    for key in ("all", "any"):
        if key in rule:
            children = [eligibility(child, inputs) for child in rule[key]]
            outcomes = [child["passed"] for child in children]
            decisive = False if key == "all" else True
            passed = decisive if decisive in outcomes else None if None in outcomes else not decisive
            return {"group": key, "passed": passed, "children": children}
    field, op, value = rule["field"], rule["op"], rule["value"]
    actual = inputs.get(field)
    if actual is None:
        passed = None
    else:
        left, right = (Decimal(actual), Decimal(value)) if field in NUMERIC_LIMITS else (actual, value)
        passed = {"eq": left == right, "gte": left >= right, "lte": left <= right}[op]
    return {**rule, "actual": actual, "passed": passed}


def evaluate_rules(definition, inputs):
    check = eligibility(definition["eligibility"], inputs)
    return {True: "ELIGIBLE", False: "INELIGIBLE", None: "REVIEW_REQUIRED"}[check["passed"]], check


def simulation_cases(raw):
    if not isinstance(raw, list) or not 2 <= len(raw) <= 100:
        raise APIError(400, "Provide 2 to 100 synthetic test cases.")
    cases = []
    for case in raw:
        if (
            not isinstance(case, dict) or set(case) != {"inputs", "expected"}
            or not isinstance(case["expected"], str) or case["expected"] not in OUTCOMES
            or not isinstance(case["inputs"], dict) or not set(case["inputs"]) <= FIELDS
        ):
            raise APIError(400, "Each case needs supported inputs and an expected eligibility outcome.")
        inputs = {
            field: category(value) if field == "category_code" else number(value, field)
            for field, value in case["inputs"].items() if value is not None
        }
        cases.append({"inputs": inputs, "expected": case["expected"]})
    if not {"ELIGIBLE", "INELIGIBLE"} <= {case["expected"] for case in cases}:
        raise APIError(400, "Include both an eligible and an ineligible test case.")
    return cases
