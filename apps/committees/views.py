"""Committee quorum deliberation and Scholar Passport API views."""
import json

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.documents.models import Application, ApplicationStatus
from apps.identity.authentication import enforce_tenant_access, require_roles, scope_tenant
from apps.identity.models import Role
from apps.notifications.models import EmailOutbox
from apps.notifications.publisher import queue_email_notification

from .models import CommitteeVote, ScholarPassport

DEFAULT_QUORUM = 2


def _vote_summary(app: Application) -> dict:
    votes = list(app.committee_votes.select_related("voter").all())
    counts = {
        "approveCount": sum(1 for v in votes if v.decision == CommitteeVote.Decision.APPROVE),
        "rejectCount": sum(1 for v in votes if v.decision == CommitteeVote.Decision.REJECT),
        "deferCount": sum(1 for v in votes if v.decision == CommitteeVote.Decision.DEFER),
        "quorumRequired": DEFAULT_QUORUM,
        "votes": [
            {
                "voterEmail": v.voter.email,
                "decision": v.decision,
                "remarks": v.remarks,
                "votedAt": v.voted_at.isoformat(),
            }
            for v in votes
        ],
    }
    return counts


@require_GET
@require_roles(Role.COMMITTEE, Role.ADMIN)
def committee_cases(request):
    status_filter = (request.GET.get("status") or ApplicationStatus.COMMITTEE_REVIEW).strip().upper()
    qs = scope_tenant(
        Application.objects.filter(status=status_filter).select_related("applicant", "scheme"),
        request.portal_user,
    )
    results = []
    for app in qs:
        row = app.to_dict(include_documents=True)
        row["quorum"] = _vote_summary(app)
        results.append(row)
    return JsonResponse({"results": results, "count": len(results)})


@csrf_exempt
@require_POST
@require_roles(Role.COMMITTEE, Role.ADMIN)
def record_committee_vote(request, application_id):
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    decision = (payload.get("decision") or "").strip().upper()
    remarks = (payload.get("remarks") or "").strip()
    if decision not in CommitteeVote.Decision.values:
        return JsonResponse({"error": "decision must be APPROVE, REJECT, or DEFER."}, status=400)

    app = get_object_or_404(Application.objects.select_related("applicant", "scheme"), id=application_id)
    if denied := enforce_tenant_access(request.portal_user, app.applicant.tenant_id):
        return denied
    if app.status not in {
        ApplicationStatus.COMMITTEE_REVIEW,
        ApplicationStatus.ELIGIBILITY_PENDING,
        ApplicationStatus.UNDER_REVIEW,
    }:
        return JsonResponse({"error": "Application is not open for committee voting."}, status=409)

    passport_data = None
    with transaction.atomic():
        CommitteeVote.objects.update_or_create(
            application=app,
            voter=request.portal_user,
            defaults={"decision": decision, "remarks": remarks},
        )
        summary = _vote_summary(app)
        if summary["approveCount"] >= DEFAULT_QUORUM:
            app.status = ApplicationStatus.FINAL_AWARDED
            app.save(update_fields=["status", "updated_at"])
            passport, created = ScholarPassport.objects.get_or_create(
                application=app,
                defaults={
                    "awarded_benefit": app.scheme.benefit_summary,
                    "academic_cycle": app.scheme.academic_cycle,
                    "issued_by": request.portal_user,
                },
            )
            if created:
                queue_email_notification(
                    to_email=app.applicant.email,
                    template_name="scholar_passport_issued",
                    recipient_name=app.applicant.full_name,
                    scheme_title=app.scheme.title,
                    app_number=app.application_number,
                    portal_url="https://student.certischolar.company",
                    priority=EmailOutbox.PRIORITY_HIGH,
                )
            passport_data = passport.to_dict()
        elif summary["rejectCount"] >= DEFAULT_QUORUM:
            app.status = ApplicationStatus.FINAL_NOT_AWARDED
            app.save(update_fields=["status", "updated_at"])
        elif summary["deferCount"] >= DEFAULT_QUORUM:
            app.status = ApplicationStatus.DEFERRED
            app.save(update_fields=["status", "updated_at"])

    result = app.to_dict(include_documents=False)
    result["quorum"] = _vote_summary(app)
    if passport_data:
        result["scholarPassport"] = passport_data
    return JsonResponse(result)


@require_GET
@require_roles(Role.STUDENT, Role.COMMITTEE, Role.ADMIN)
def list_passports(request):
    user = request.portal_user
    qs = ScholarPassport.objects.select_related("application__applicant", "application__scheme")
    if user.role == Role.STUDENT:
        qs = qs.filter(application__applicant=user)
    else:
        qs = scope_tenant(qs, user, field="application__applicant__tenant_id")
    return JsonResponse({"results": [p.to_dict() for p in qs], "count": qs.count()})
