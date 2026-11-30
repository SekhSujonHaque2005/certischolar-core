"""Student appeals with an independent resolution and preserved decisions."""

from datetime import timedelta

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.models import ApplicationStatus
from apps.documents.workflow import accessible_application, command, complete_command, enforce_version, etag, event, notify_student
from apps.identity.authentication import require_roles
from apps.identity.models import Role, User
from certischolar.api import APIError, json_object, page, text_value, uuid_value

from .models import ApplicationAppeal
from .views import quorum_required

APPEALABLE = {
    ApplicationStatus.FINAL_NOT_AWARDED: ("committee.rejection_finalized",),
    ApplicationStatus.DEFERRED: ("committee.deferred", "committee.quota_reached"),
}


def appeal_data(appeal):
    return {
        "id": str(appeal.pk), "applicationId": str(appeal.application_id), "decisionId": str(appeal.decision_event_id),
        "status": appeal.status, "reason": appeal.reason, "resolution": appeal.resolution or None,
        "filedAt": appeal.filed_at.isoformat(),
        "resolvedAt": appeal.resolved_at.isoformat() if appeal.resolved_at else None,
    }


def appeal_response(app, appeal, status=200):
    return JsonResponse(appeal_data(appeal), status=status, headers={"ETag": etag(app)})


@require_GET
@require_roles(Role.ADMIN)
def appeal_queue(request):
    actor = request.portal_user
    if not actor.has_perm("committees.resolve_application_appeal"):
        raise APIError(403, "Institutional appeal resolution permission is required.")
    status = text_value(request.GET, "status", 16) or ApplicationAppeal.Status.OPEN
    if status not in ApplicationAppeal.Status.values:
        raise APIError(400, "status must be OPEN, UPHELD or REOPENED.")
    appeals = ApplicationAppeal.objects.filter(
        application__applicant__tenant_id=actor.tenant_id, status=status,
    ).order_by("filed_at", "pk")
    return page(request, appeals, appeal_data)


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT, Role.ADMIN)
def application_appeal(request, application_id):
    if request.method == "GET":
        if request.portal_user.role == Role.ADMIN and not request.portal_user.has_perm("committees.resolve_application_appeal"):
            raise APIError(403, "Institutional appeal resolution permission is required.")
        app = accessible_application(request, application_id)
        return appeal_response(app, get_object_or_404(ApplicationAppeal, application=app))
    if request.portal_user.role != Role.STUDENT:
        raise APIError(403, "Only the applicant can file an appeal.")
    payload = json_object(request, allowed={"reason"})
    reason = text_value(payload, "reason", 1000, required=True)
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        record = command(request, "file-application-appeal", {"application": str(app.id), "reason": reason})
        current = ApplicationAppeal.objects.filter(application=app).first()
        if current:
            if (record and record.resource_id == current.id) or current.reason == reason:
                complete_command(record, current.id)
                return appeal_response(app, current, status=201)
            raise APIError(409, "An appeal has already been filed for this application.")
        enforce_version(request, app, required=True)
        window = app.policy_snapshot.get("governed_policy", {}).get("appeal_days", 0)
        decision = app.workflow_events.filter(event__in=APPEALABLE.get(app.status, ())).first()
        if not window or not decision or timezone.now() > decision.created_at + timedelta(days=window):
            raise APIError(409, "The application has no appealable decision within the approved appeal window.")
        appeal = ApplicationAppeal.objects.create(
            application=app, filed_by=request.portal_user, decision_event=decision, reason=reason,
        )
        event(request, app, "appeal.filed", appeal_id=str(appeal.id), decision_id=str(decision.id))
        app.save(update_fields=["updated_at"])
        complete_command(record, appeal.pk)
    return appeal_response(app, appeal, status=201)


def independent_panel(app, payload):
    values = payload.get("committee_member_ids")
    if not isinstance(values, list) or not quorum_required(app) <= len(values) <= 20:
        raise APIError(400, "Supply enough independent committee members to meet the approved quorum.")
    ids = {uuid_value(value, "committee_member_ids") for value in values}
    if len(ids) != len(values):
        raise APIError(400, "Committee member IDs must be distinct.")
    excluded = set(app.committee_members.values_list("pk", flat=True))
    excluded.update(app.committee_votes.values_list("voter_id", flat=True))
    excluded.update((app.applicant_id, app.assigned_reviewer_id))
    members = list(User.objects.filter(
        pk__in=ids, tenant_id=app.applicant.tenant_id, role=Role.COMMITTEE, is_active=True,
    ).exclude(pk__in=excluded - {None}))
    if len(members) != len(ids):
        raise APIError(400, "Every panel member must be an active committee member from a different panel in this institution.")
    return members


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def resolve_appeal(request, application_id):
    actor = request.portal_user
    if not actor.has_perm("committees.resolve_application_appeal"):
        raise APIError(403, "Institutional appeal resolution permission is required.")
    payload = json_object(request, allowed={"status", "resolution", "committee_member_ids"})
    resolution = text_value(payload, "resolution", 1000, required=True)
    status = text_value(payload, "status", 16, required=True)
    if status not in {ApplicationAppeal.Status.UPHELD, ApplicationAppeal.Status.REOPENED}:
        raise APIError(400, "Choose UPHELD or REOPENED.")
    if status == ApplicationAppeal.Status.UPHELD and "committee_member_ids" in payload:
        raise APIError(400, "Use committee_member_ids only when reopening an application.")
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        appeal = get_object_or_404(ApplicationAppeal, application=app)
        record = command(request, "resolve-application-appeal", {"application": str(app.pk), **payload})
        if record and record.resource_id:
            return appeal_response(app, appeal)
        enforce_version(request, app, required=True)
        if (
            actor.pk in {app.applicant_id, app.assigned_reviewer_id}
            or app.committee_members.filter(pk=actor.pk).exists()
            or app.committee_votes.filter(voter=actor).exists()
        ):
            raise APIError(403, "The appeal resolver must be independent of the prior decision.")
        if appeal.status != ApplicationAppeal.Status.OPEN or app.status not in APPEALABLE:
            raise APIError(409, "Only an open appeal of the current decision can be resolved.")
        if status == ApplicationAppeal.Status.REOPENED:
            members = independent_panel(app, payload)
            app.committee_members.set(members)
            app.committee_round += 1
            app.status = ApplicationStatus.COMMITTEE_REVIEW
            event(
                request, app, "appeal.panel_assigned", appeal_id=str(appeal.pk),
                round=app.committee_round, committee_ids=sorted(str(member.pk) for member in members),
            )
        app.save(update_fields=["status", "committee_round", "updated_at"])
        appeal.status = status
        appeal.resolution = resolution
        appeal.resolved_by = actor
        appeal.resolved_at = timezone.now()
        appeal.save(update_fields=["status", "resolution", "resolved_by", "resolved_at"])
        event(request, app, "appeal.resolved", appeal_id=str(appeal.pk), status=status, reason=resolution)
        notify_student(app, "application_appeal_resolved")
        complete_command(record, appeal.pk)
    return appeal_response(app, appeal)
