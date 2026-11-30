"""Tenant-scoped policy governance, simulation, and ranking API."""

from django.db import transaction
from django.db.models import F, Max, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.models import Application, ApplicationStatus
from apps.documents.workflow import accessible_application, capture_policy, command, complete_command
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.operations import tenant_schemes
from apps.schemes.models import ScholarshipScheme
from certischolar.api import APIError, json_object, page, text_value

from .engine import EVALUATOR_VERSION
from .models import EvaluationRecord, RankingRun, SchemePolicy
from .policy import evaluate_rules, simulation_cases, validate_definition
from .ranking import seal_ranking


def policies(request, code):
    return SchemePolicy.objects.filter(tenant_id=request.portal_user.tenant_id, scheme__code=code)


def eligible_schemes(request):
    return ScholarshipScheme.objects.filter(tenant_schemes(request.portal_user.tenant_id))


def policy_data(policy):
    return {
        "id": str(policy.pk), "version": policy.version, "status": policy.status,
        "sourceReference": policy.source_reference, "definition": policy.definition,
        "schemeSnapshot": policy.scheme_snapshot,
        "createdBy": str(policy.created_by_id), "createdAt": policy.created_at.isoformat(),
        "approvedBy": str(policy.approved_by_id) if policy.approved_by_id else None,
        "approvedAt": policy.approved_at.isoformat() if policy.approved_at else None,
        "approvalReason": policy.approval_reason,
        "publishedBy": str(policy.published_by_id) if policy.published_by_id else None,
        "publishedAt": policy.published_at.isoformat() if policy.published_at else None,
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def scheme_policies(request, code):
    if request.method == "GET":
        get_object_or_404(eligible_schemes(request), code=code)
        return page(request, policies(request, code), policy_data)
    data = json_object(request, allowed={"source_reference", "definition"})
    source = text_value(data, "source_reference", 500, required=True)
    with transaction.atomic():
        scheme = get_object_or_404(eligible_schemes(request).select_for_update(), code=code)
        record = command(request, "create-scheme-policy", {"scheme": code, **data})
        rows = policies(request, code)
        if record and record.resource_id:
            policy = get_object_or_404(rows, pk=record.resource_id)
        else:
            definition = validate_definition(data.get("definition"), scheme.quota_seats)
            snapshot = capture_policy(scheme, tenant_id=request.portal_user.tenant_id, include_published=False)
            snapshot.pop("version")
            policy = SchemePolicy.objects.create(
                scheme=scheme, tenant_id=request.portal_user.tenant_id,
                version=(rows.aggregate(max_version=Max("version"))["max_version"] or 0) + 1,
                source_reference=source, definition=definition, scheme_snapshot=snapshot, created_by=request.portal_user,
            )
            complete_command(record, policy.pk)
    response = JsonResponse(policy_data(policy), status=201)
    response["Location"] = f"/api/v1/schemes/{code}/policies/{policy.pk}/"
    return response


@require_GET
@require_roles(Role.ADMIN)
def scheme_policy(request, code, policy_id):
    return JsonResponse(policy_data(get_object_or_404(policies(request, code), pk=policy_id)))


def simulation_data(record, *, include_cases=False):
    result = {
        "id": str(record.pk), "passed": record.passed,
        "baselinePolicyId": str(record.baseline_policy_id) if record.baseline_policy_id else None,
        "executedBy": str(record.executed_by_id), "createdAt": record.created_at.isoformat(), "mode": "SYNTHETIC",
    }
    if include_cases:
        result["cases"] = record.results
    return result


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def policy_simulations(request, code, policy_id):
    rows = policies(request, code)
    if request.method == "GET":
        policy = get_object_or_404(rows, pk=policy_id)
        return page(request, policy.simulations.defer("results"), simulation_data)
    data = json_object(request, allowed={"cases"})
    cases = simulation_cases(data.get("cases"))
    with transaction.atomic():
        policy = get_object_or_404(rows.select_for_update(of=("self",)), pk=policy_id)
        record = command(request, "simulate-scheme-policy", {"policy": str(policy_id), "cases": cases})
        if record and record.resource_id:
            simulation = get_object_or_404(policy.simulations, pk=record.resource_id)
        else:
            if policy.status not in (SchemePolicy.Status.DRAFT, SchemePolicy.Status.TESTED):
                raise APIError(409, "Only a draft or tested policy can be simulated.")
            baseline = rows.filter(status=SchemePolicy.Status.PUBLISHED).first()
            results = []
            for case in cases:
                result, trace = evaluate_rules(policy.definition, case["inputs"])
                comparison = evaluate_rules(baseline.definition, case["inputs"])[0] if baseline else None
                results.append({**case, "result": result, "baseline": comparison, "trace": trace})
            passed = all(row["result"] == row["expected"] for row in results)
            simulation = policy.simulations.create(
                executed_by=request.portal_user, baseline_policy=baseline, passed=passed, results=results,
            )
            policy.status = SchemePolicy.Status.TESTED if passed else SchemePolicy.Status.DRAFT
            policy.save(update_fields=["status"])
            complete_command(record, simulation.pk)
    response = JsonResponse(simulation_data(simulation, include_cases=True), status=201)
    response["Location"] = f"/api/v1/schemes/{code}/policies/{policy_id}/simulations/{simulation.pk}/"
    return response


@require_GET
@require_roles(Role.ADMIN)
def policy_simulation_detail(request, code, policy_id, simulation_id):
    policy = get_object_or_404(policies(request, code), pk=policy_id)
    simulation = get_object_or_404(policy.simulations, pk=simulation_id)
    return JsonResponse(simulation_data(simulation, include_cases=True))


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def policy_transition(request, code, policy_id):
    user = request.portal_user
    if not user.has_perm("evaluations.approve_scheme_policy"):
        raise APIError(403, "Institutional policy approval permission is required.")
    data = json_object(request, allowed={"action", "reason"})
    action = text_value(data, "action", 16, required=True)
    reason = text_value(data, "reason", 1000, required=action == "APPROVE")
    if action not in {"APPROVE", "PUBLISH"} or (action == "PUBLISH" and reason):
        raise APIError(400, "Choose APPROVE with a reason or PUBLISH.")
    with transaction.atomic():
        scheme = get_object_or_404(eligible_schemes(request).select_for_update(), code=code)
        rows = policies(request, code)
        policy = get_object_or_404(rows.select_for_update(of=("self",)), pk=policy_id)
        record = command(request, "transition-scheme-policy", {"policy": str(policy_id), **data})
        if not (record and record.resource_id):
            if action == "APPROVE":
                approve_policy(policy, user, reason)
            else:
                publish_policy(policy, rows, scheme, user)
            complete_command(record, policy.pk)
    return JsonResponse(policy_data(policy))


def approve_policy(policy, user, reason):
    if policy.created_by_id == user.id:
        raise APIError(403, "A policy author cannot approve their own policy.")
    if policy.status != SchemePolicy.Status.TESTED or not policy.simulations.values_list("passed", flat=True).first():
        raise APIError(409, "Policy approval requires a passing simulation.")
    policy.status = SchemePolicy.Status.APPROVED
    policy.approved_by = user
    policy.approved_at = timezone.now()
    policy.approval_reason = reason
    policy.save(update_fields=["status", "approved_by", "approved_at", "approval_reason"])


def publish_policy(policy, rows, scheme, user):
    if policy.status != SchemePolicy.Status.APPROVED or policy.approved_by_id != user.id:
        raise APIError(409, "The independent approver must publish the approved policy.")
    current = capture_policy(scheme, tenant_id=policy.tenant_id, include_published=False)
    current.pop("version")
    if current != policy.scheme_snapshot or not scheme.is_active or scheme.deadline < timezone.localdate():
        raise APIError(409, "The scheme changed or closed after drafting. Publish a current policy for an open scheme.")
    existing = Application.objects.filter(applicant__tenant_id=user.tenant_id, scheme=scheme).filter(
        Q(submitted_at__isnull=False) | ~Q(status__in=[ApplicationStatus.DRAFT, ApplicationStatus.WITHDRAWN]),
    )
    if existing.exists():
        raise APIError(409, "This scheme already has submissions in the institution. Use a separate scheme for the next policy cycle.")
    active = rows.filter(status=SchemePolicy.Status.PUBLISHED).first()
    expected = policy.simulations.values_list("baseline_policy_id", flat=True).first()
    if (active.pk if active else None) != expected:
        raise APIError(409, "The policy baseline changed after simulation. Create and simulate a new draft.")
    if active:
        active.status = SchemePolicy.Status.SUPERSEDED
        active.save(update_fields=["status"])
    policy.status = SchemePolicy.Status.PUBLISHED
    policy.published_by = user
    policy.published_at = timezone.now()
    policy.save(update_fields=["status", "published_by", "published_at"])


def run_data(run):
    return {
        "id": str(run.pk), "policyId": str(run.policy_id), "algorithm": run.algorithm_version,
        "summary": run.summary, "createdAt": run.created_at.isoformat(),
    }


def entry_data(entry):
    return {
        "applicationId": str(entry.application_id), "evaluationId": str(entry.evaluation_id),
        "eligibility": entry.evaluation.result, "rank": entry.rank,
        "score": str(entry.score) if entry.score is not None else None,
        "bucket": entry.bucket or None, "allocation": entry.allocation, "evidence": entry.evidence,
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def policy_ranking(request, code, policy_id):
    rows = policies(request, code)
    if request.method == "GET":
        run = get_object_or_404(RankingRun, policy__in=rows, policy_id=policy_id)
        return JsonResponse(run_data(run))
    json_object(request, allowed=set(), empty=True)
    with transaction.atomic():
        scheme = get_object_or_404(eligible_schemes(request).select_for_update(), code=code)
        policy = get_object_or_404(rows.select_for_update(of=("self",)), pk=policy_id)
        run = RankingRun.objects.filter(policy=policy).first()
        if run is not None:
            return JsonResponse(run_data(run))
        if policy.status != SchemePolicy.Status.PUBLISHED or scheme.deadline >= timezone.localdate():
            raise APIError(409, "Ranking requires a published policy and a closed submission window.")
        run = seal_ranking(policy, request.portal_user)
    return JsonResponse(run_data(run), status=201)


@require_GET
@require_roles(Role.ADMIN)
def policy_ranking_entries(request, code, policy_id):
    run = get_object_or_404(RankingRun, policy__in=policies(request, code), policy_id=policy_id)
    entries = run.entries.select_related("evaluation").order_by(F("rank").asc(nulls_last=True), "application_id")
    return page(request, entries, entry_data)


@require_GET
@require_roles(Role.ADMIN, Role.COMMITTEE)
def application_evaluations(request, application_id):
    application = accessible_application(request, application_id)
    return page(request, application.evaluations.all(), lambda record: {
        "id": str(record.pk), "result": record.result, "trigger": record.trigger,
        "policyVersion": record.checks_json.get("policy_version"),
        "reproducible": record.input_snapshot.get("evaluator") == EVALUATOR_VERSION,
        "createdAt": record.created_at.isoformat(),
    })


@require_GET
@require_roles(Role.ADMIN, Role.COMMITTEE)
def reproduce_evaluation(request, application_id, evaluation_id):
    application = accessible_application(request, application_id)
    record = get_object_or_404(EvaluationRecord, pk=evaluation_id, application=application)
    snapshot = record.input_snapshot
    if snapshot.get("evaluator") != EVALUATOR_VERSION:
        raise APIError(409, "The evaluation has no reproducible snapshot for this evaluator version.")
    result, trace = evaluate_rules(snapshot["policy"]["governed_policy"], snapshot["inputs"])
    return JsonResponse({
        "evaluationId": str(record.pk), "policyVersion": snapshot["policy"]["version"],
        "matches": record.result == result and record.checks_json["checks"] == [trace],
        "recordedResult": record.result, "reproducedResult": result,
        "trace": trace, "provenance": snapshot["provenance"],
    })
