"""Tenant-safe portal inbox notifications for all 5 CertiScholar roles."""

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from certischolar.api import APIError, json_object, page, text_value

from .models import InboxNotification

ALL_ROLES = (Role.STUDENT, Role.REVIEWER, Role.COMMITTEE, Role.ADMIN, Role.AGENCY)

TITLES = {
    "application_submitted": "Application received",
    "needs_reupload": "Document update required",
    "scholar_passport_issued": "Scholarship approved",
    "application_not_awarded": "Application decision available",
    "application_deferred": "Application decision deferred",
    "application_appeal_resolved": "Application appeal resolved",
    "reviewer_assigned": "Application assigned for review",
    "committee_assigned": "Application assigned to committee docket",
    "appeal_filed": "Student appeal submitted",
    "renewal_submitted": "Award renewal submitted",
    "onboarding_submitted": "Onboarding document awaiting verification",
    "onboarding_decision": "Onboarding verification updated",
}


def inbox_rows(request):
    user = request.portal_user
    return InboxNotification.objects.filter(
        recipient=user, recipient__tenant_id=user.tenant_id,
    )


def notification_data(item):
    return {
        "id": str(item.id),
        "applicationId": str(item.application_id) if item.application_id else None,
        "kind": item.kind,
        "title": TITLES.get(item.kind, item.kind.replace("_", " ").title()),
        "createdAt": item.created_at.isoformat(),
        "readAt": item.read_at.isoformat() if item.read_at else None,
    }


@require_GET
@require_roles(*ALL_ROLES)
def list_inbox(request):
    rows = inbox_rows(request)
    unread = text_value(request.GET, "unread", 5).lower()
    if unread and unread not in {"true", "false"}:
        raise APIError(400, "unread must be true or false.")
    if unread:
        rows = rows.filter(read_at__isnull=unread == "true")
    return page(request, rows, notification_data)


@csrf_exempt
@require_POST
@require_roles(*ALL_ROLES)
def mark_read(request, notification_id):
    json_object(request, allowed=(), empty=True)
    rows = inbox_rows(request).filter(pk=notification_id)
    rows.filter(read_at__isnull=True).update(read_at=timezone.now())
    return JsonResponse(notification_data(get_object_or_404(rows)))


@csrf_exempt
@require_POST
@require_roles(*ALL_ROLES)
def mark_all_read(request):
    json_object(request, allowed=(), empty=True)
    updated = inbox_rows(request).filter(read_at__isnull=True).update(read_at=timezone.now())
    return JsonResponse({"markedRead": updated})
