"""Committee decisions and passport access within the assigned case panel."""

from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.documents.models import ApplicationStatus
from apps.documents.workflow import (
    COMMITTEE_STATES, accessible_application, command, complete_command, enforce_version,
    etag, event, notify_student, visible_applications,
)
from apps.evaluations.models import RankingEntry
from apps.identity.authentication import require_roles, require_verified_onboarding
from apps.identity.models import Role
from apps.schemes.models import ScholarshipScheme
from certischolar.api import APIError, json_object, page, text_value

from .models import CommitteeVote, ScholarPassport

DEFAULT_QUORUM = 2


def current_votes(app):
    return app.committee_votes.filter(round_number=app.committee_round)


def quorum_required(app):
    return app.policy_snapshot.get("governed_policy", {}).get("quorum", DEFAULT_QUORUM)


def ranking_entry(app):
    if "governed_policy" not in app.policy_snapshot:
        return None
    return RankingEntry.objects.filter(
        run__policy_id=app.policy_snapshot["version"], application=app,
        run__policy__tenant_id=app.applicant.tenant_id,
    ).select_related("evaluation").first()


def vote_summary(votes, quorum):
    votes = list(votes)
    return {
        "approveCount": sum(v.decision == CommitteeVote.Decision.APPROVE for v in votes),
        "rejectCount": sum(v.decision == CommitteeVote.Decision.REJECT for v in votes),
        "deferCount": sum(v.decision == CommitteeVote.Decision.DEFER for v in votes),
        "quorumRequired": quorum,
        "votes": [
            {
                "voterId": str(v.voter_id), "decision": v.decision, "remarks": v.remarks,
                "overrideBasis": v.override_basis, "votedAt": v.voted_at.isoformat(),
            }
            for v in votes
        ],
    }


@require_GET
@require_roles(Role.COMMITTEE, Role.ADMIN)
def committee_cases(request):
    state = text_value(request.GET, "status", 32).upper() or ApplicationStatus.COMMITTEE_REVIEW
    if state not in COMMITTEE_STATES:
        raise APIError(400, "status must be a committee workflow state.")
    rows = visible_applications(request.portal_user, documents=True).filter(status=state).prefetch_related("committee_votes")

    def serialize(app):
        data = app.to_dict(include_documents=True)
        data["committeeRound"] = app.committee_round
        data["quorum"] = vote_summary(
            (vote for vote in app.committee_votes.all() if vote.round_number == app.committee_round), quorum_required(app),
        )
        return data

    return page(request, rows, serialize)


@csrf_exempt
@require_POST
@require_roles(Role.COMMITTEE)
def record_committee_vote(request, application_id):
    require_verified_onboarding(request.portal_user, "Complete staff verification before recording committee votes.")
    payload = json_object(request, allowed={"decision", "remarks", "override_basis", "no_conflict"})
    decision = text_value(payload, "decision", 16, required=True).upper()
    remarks = text_value(payload, "remarks", 1000, required=True)
    basis = text_value(payload, "override_basis", 500)
    if decision not in CommitteeVote.Decision.values:
        raise APIError(400, "Choose APPROVE, REJECT, or DEFER.")

    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        record = command(request, "committee-vote", {
            "id": str(application_id), "decision": decision, "remarks": remarks,
            **{key: payload[key] for key in ("override_basis", "no_conflict") if key in payload},
        })
        if record and record.resource_id:
            return vote_response(app, replayed=True)
        existing = current_votes(app).filter(voter=request.portal_user).first()
        if existing:
            if existing.decision == decision and existing.remarks == remarks and existing.override_basis == basis:
                complete_command(record, app.id)
                return vote_response(app, replayed=True)
            raise APIError(409, "A recorded committee vote cannot be changed through this endpoint.")
        governed = "governed_policy" in app.policy_snapshot
        enforce_version(request, app, required=governed)
        if app.status != ApplicationStatus.COMMITTEE_REVIEW or not app.policy_snapshot:
            raise APIError(409, "This application is not open for committee voting.")
        if decision == CommitteeVote.Decision.APPROVE and app.rule_engine_result != "ELIGIBLE":
            raise APIError(409, "An award requires an eligible case under the configured scheme rules.")
        if request.portal_user.pk in {app.applicant_id, app.assigned_reviewer_id}:
            raise APIError(403, "A person involved as applicant or reviewer cannot vote.")
        if governed and payload.get("no_conflict") is not True:
            raise APIError(400, "An explicit conflict-of-interest declaration is required.")
        entry = ranking_entry(app)
        if governed and entry is None:
            raise APIError(409, "This case requires a sealed ranking before committee voting.")
        provisional = entry is not None and entry.allocation == RankingEntry.Allocation.PROVISIONAL
        if governed and decision == CommitteeVote.Decision.APPROVE and not provisional:
            raise APIError(409, "An award requires a provisional seat under the approved policy.")
        if bool(basis) != (provisional and decision == CommitteeVote.Decision.REJECT):
            raise APIError(400, "Supply the policy basis when voting to reject a provisional allocation.")

        vote = app.committee_votes.create(
            voter=request.portal_user, decision=decision, remarks=remarks,
            round_number=app.committee_round, override_basis=basis,
        )
        event(
            request, app, "committee.vote_recorded", vote_id=str(vote.id), decision=decision,
            reason=remarks, round=app.committee_round, override_basis=basis, no_conflict=payload.get("no_conflict") is True,
        )
        eligible_voters = app.committee_members.filter(role=Role.COMMITTEE, is_active=True, tenant_id=app.applicant.tenant_id)
        signoffs = list(current_votes(app).filter(voter__in=eligible_voters, decision=decision, override_basis=basis))
        if len(signoffs) >= quorum_required(app):
            advance_committee_decision(request, app, vote, signoffs, entry)
        app.save(update_fields=["status", "updated_at"])
        complete_command(record, app.id)
        return vote_response(app)


def advance_committee_decision(request, app, vote, signoffs, entry):
    evidence = {
        "round": app.committee_round, "policy_version": app.policy_snapshot["version"],
        "vote_ids": [str(signoff.id) for signoff in signoffs], "override_basis": vote.override_basis,
        "evaluation_id": str(entry.evaluation_id) if entry else None,
        "ranking_id": str(entry.run_id) if entry else None,
        "allocation": entry.allocation if entry else None,
    }
    if vote.decision == CommitteeVote.Decision.APPROVE:
        scheme = ScholarshipScheme.objects.select_for_update().get(pk=app.scheme_id)
        passports = ScholarPassport.objects.filter(application__scheme=scheme)
        if entry is not None:
            passports = passports.filter(application__applicant__tenant_id=app.applicant.tenant_id)
        if passports.count() >= app.policy_snapshot["quota_seats"]:
            app.status = ApplicationStatus.DEFERRED
            event(request, app, "committee.quota_reached", **evidence)
            notify_student(app, "application_deferred")
        else:
            app.status = ApplicationStatus.FINAL_AWARDED
            passport = ScholarPassport.objects.create(
                application=app, awarded_benefit=app.policy_snapshot["benefit"],
                academic_cycle=app.policy_snapshot["academic_cycle"], issued_by=request.portal_user,
            )
            event(request, app, "committee.award_finalized", passport_id=str(passport.id), **evidence)
            notify_student(app, "scholar_passport_issued")
    elif vote.decision == CommitteeVote.Decision.REJECT:
        app.status = ApplicationStatus.FINAL_NOT_AWARDED
        event(request, app, "committee.rejection_finalized", **evidence)
        notify_student(app, "application_not_awarded")
    elif vote.decision == CommitteeVote.Decision.DEFER:
        app.status = ApplicationStatus.DEFERRED
        event(request, app, "committee.deferred", **evidence)
        notify_student(app, "application_deferred")


def vote_response(app, *, replayed=False):
    data = app.to_dict()
    data["committeeRound"] = app.committee_round
    data["quorum"] = vote_summary(current_votes(app), quorum_required(app))
    passport = ScholarPassport.objects.filter(application=app).select_related(
        "application__applicant", "application__scheme"
    ).first()
    if passport:
        data["scholarPassport"] = passport.to_dict()
    headers = {"ETag": etag(app)}
    if replayed:
        headers["Idempotency-Replayed"] = "true"
    return JsonResponse(data, headers=headers)


@require_GET
@require_roles(Role.STUDENT, Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
def decision_context(request, application_id):
    app = accessible_application(request, application_id)
    entry = ranking_entry(app)
    final_event = app.workflow_events.filter(event__in=[
        "committee.award_finalized", "committee.rejection_finalized", "committee.deferred", "committee.quota_reached",
    ]).first()
    return JsonResponse({
        "applicationId": str(app.id), "eligibility": app.rule_engine_result,
        "policyVersion": app.policy_snapshot.get("version"), "committeeRound": app.committee_round,
        "workflowStatus": app.status,
        "merit": {"rank": entry.rank, "score": str(entry.score)} if entry and entry.score is not None else None,
        "allocation": {"status": entry.allocation, "bucket": entry.bucket or None} if entry else None,
        "lastDecision": {"id": str(final_event.id), "type": final_event.event, "at": final_event.created_at.isoformat()}
        if final_event else None,
    }, headers={"ETag": etag(app)})


@require_GET
@require_roles(Role.STUDENT, Role.COMMITTEE, Role.ADMIN)
def list_passports(request):
    rows = ScholarPassport.objects.filter(application__in=visible_applications(request.portal_user)).select_related(
        "application__applicant", "application__scheme"
    ).order_by("-issued_at", "id")
    return page(request, rows, lambda passport: passport.to_dict())
