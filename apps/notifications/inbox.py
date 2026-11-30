"""Tenant-safe student notifications, independent of provider delivery."""

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from certischolar.api import APIError, json_object, page, text_value

from .models import InboxNotification

TITLES = {
    "application_submitted": "Application received",
    "needs_reupload": "Document update required",
    "scholar_passport_issued": "Scholarship approved",
    "application_not_awarded": "Application decision available",
    "application_deferred": "Application decision deferred",
    "application_appeal_resolved": "Application appeal resolved",
}


def inbox_rows(request):
    user = request.portal_user
    return InboxNotification.objects.filter(
        recipient=user, application__applicant=user, application__applicant__tenant_id=user.tenant_id,
    )


def notification_data(item):
    return {
        "id": str(item.id), "applicationId": str(item.application_id), "kind": item.kind,
        "title": TITLES.get(item.kind, "Application update"),
        "createdAt": item.created_at.isoformat(), "readAt": item.read_at.isoformat() if item.read_at else None,
    }


@require_GET
@require_roles(Role.STUDENT)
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
@require_roles(Role.STUDENT)
def mark_read(request, notification_id):
    json_object(request, allowed=(), empty=True)
    rows = inbox_rows(request).filter(pk=notification_id)
    rows.filter(read_at__isnull=True).update(read_at=timezone.now())
    return JsonResponse(notification_data(get_object_or_404(rows)))
