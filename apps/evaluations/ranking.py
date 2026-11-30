"""Compute a sealed cohort ranking using reviewed, frozen inputs."""

from collections import defaultdict
from decimal import Decimal
from itertools import groupby

from django.db.models import OuterRef, Subquery

from apps.documents.models import Application, ApplicationStatus
from certischolar.api import APIError

from .models import EvaluationRecord, RankingEntry, RankingRun

ALGORITHM_VERSION = "merit-v1"
MAX_COHORT = 10_000


def policy_applications(policy):
    return Application.objects.filter(
        scheme_id=policy.scheme_id, applicant__tenant_id=policy.tenant_id,
        policy_snapshot__version=str(policy.pk),
    )


def score_evidence(application, evaluation, definition):
    inputs = evaluation.input_snapshot["inputs"]
    weights = definition["merit"]
    tie_break = definition["tie_break"]
    required = set(weights) | set(tie_break)
    required.discard("submitted_at")
    if len(definition["quota"]) > 1:
        required.add("category_code")
    missing = sorted(field for field in required if inputs.get(field) is None)
    if "submitted_at" in tie_break and application.submitted_at is None:
        missing.append("submitted_at")
    if missing:
        return None, {"reason": "MISSING_RANKING_INPUTS", "fields": missing}

    breakdown = {}
    if "percentage" in weights:
        breakdown["percentage"] = Decimal(inputs["percentage"]) * weights["percentage"] / 100
    if "annual_income" in weights:
        # Use the reviewed income only for comparative ordering. The policy weight is
        # the maximum contribution, reached at zero income and declining to zero.
        ceiling = Decimal(definition["income_scale"])
        breakdown["annual_income"] = max(Decimal(0), ceiling - inputs["annual_income"]) * weights["annual_income"] / ceiling
    score = sum(breakdown.values()).quantize(Decimal("0.000001"))

    tie_values = []
    for field in tie_break:
        if field == "percentage":
            tie_values.append(-Decimal(inputs[field]))
        elif field == "annual_income":
            tie_values.append(inputs[field])
        else:
            tie_values.append(application.submitted_at)

    return (-score, *tie_values), {
        "contributions": {field: str(value.quantize(Decimal("0.000001"))) for field, value in breakdown.items()},
        "tieBreak": [
            {"field": field, "value": application.submitted_at.isoformat() if field == "submitted_at" else inputs[field]}
            for field in tie_break
        ],
    }


def seal_ranking(policy, actor):
    cohort = policy_applications(policy).exclude(status=ApplicationStatus.WITHDRAWN)
    latest = EvaluationRecord.objects.filter(application_id=OuterRef("pk")).values("pk")[:1]
    cases = list(cohort.annotate(evaluation_id=Subquery(latest)).order_by("pk")[:MAX_COHORT + 1])
    if not cases:
        raise APIError(409, "The scheme has no submitted applications for this policy.")
    if len(cases) > MAX_COHORT:
        raise APIError(409, "The cohort exceeds the supported ranking batch size.")
    if any(app.status != ApplicationStatus.COMMITTEE_REVIEW for app in cases):
        raise APIError(409, "All submitted cases must finish reviewer triage before ranking.")
    evaluations = EvaluationRecord.objects.in_bulk({app.evaluation_id for app in cases if app.evaluation_id})
    quotas = policy.definition["quota"]
    buckets = defaultdict(list)
    held_buckets = set()
    entries = []
    for app in cases:
        evaluation = evaluations.get(app.evaluation_id)
        if (
            evaluation is None or evaluation.checks_json.get("policy_version") != str(policy.pk)
            or evaluation.result not in {"ELIGIBLE", "INELIGIBLE", "REVIEW_REQUIRED"}
        ):
            raise APIError(409, "Each case requires a completed evaluation for this policy.")

        entry = RankingEntry(application_id=app.pk, evaluation=evaluation, evidence={})
        entries.append(entry)
        if evaluation.result == "INELIGIBLE":
            entry.allocation = RankingEntry.Allocation.INELIGIBLE
            continue
        code = evaluation.input_snapshot["inputs"]["category_code"]
        entry.bucket = code if code in quotas else "GENERAL" if code or len(quotas) == 1 else ""
        if evaluation.result == "REVIEW_REQUIRED":
            key, entry.evidence = None, {"reason": "INCOMPLETE_ELIGIBILITY"}
        else:
            key, entry.evidence = score_evidence(app, evaluation, policy.definition)
        if key is None:
            entry.allocation = RankingEntry.Allocation.EXCEPTION
            if policy.definition["unresolved"] == "HOLD":
                held_buckets.update([entry.bucket] if entry.bucket else quotas)
            continue
        entry.score = -key[0]
        buckets[entry.bucket].append((key, entry))

    summary = {}
    for bucket, seats in quotas.items():
        candidates = sorted(buckets[bucket], key=lambda pair: pair[0])
        remaining, rank, blocked = seats, 1, False
        for _, group in groupby(candidates, key=lambda pair: pair[0]):
            tied = [entry for _, entry in group]
            if 0 < remaining < len(tied):
                blocked = True
                for entry in tied:
                    entry.evidence["reason"] = "TIE_AT_QUOTA_BOUNDARY"
            if blocked and "reason" not in tied[0].evidence:
                for entry in tied:
                    entry.evidence["reason"] = "HIGHER_TIE_BLOCKS_ALLOCATION"
            if bucket in held_buckets:
                for entry in tied:
                    entry.evidence["reason"] = "UNRESOLVED_CASE_HOLDS_BUCKET"
                allocation = RankingEntry.Allocation.EXCEPTION
            elif blocked:
                allocation = RankingEntry.Allocation.EXCEPTION
            elif remaining >= len(tied):
                allocation = RankingEntry.Allocation.PROVISIONAL
                remaining -= len(tied)
            else:
                allocation = RankingEntry.Allocation.WAITLISTED
            for entry in tied:
                entry.rank = rank
                entry.allocation = allocation
            rank += len(tied)
        summary[bucket] = {
            "seats": seats, "demand": len(candidates), "provisional": seats - remaining,
            "unallocated": remaining, "held": bucket in held_buckets or blocked,
        }

    run = RankingRun.objects.create(
        policy=policy, created_by=actor, algorithm_version=ALGORITHM_VERSION,
        summary={
            "cohortSize": len(entries), "buckets": summary,
            "outcomes": {
                outcome: sum(entry.allocation == outcome for entry in entries)
                for outcome in RankingEntry.Allocation.values
            },
        },
    )
    for entry in entries:
        entry.run = run
    RankingEntry.objects.bulk_create(entries, batch_size=500)
    return run
