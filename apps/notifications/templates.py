"""Governed notification templates with a restricted substitution language."""

import re
from html import escape

from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.operations import audit, institution, require_permission, require_revision, resource
from certischolar.api import APIError, json_object, page, text_value

from .models import NotificationTemplate

NAMES = {
    "application_submitted", "needs_reupload", "scholar_passport_issued", "application_not_awarded",
    "application_deferred", "application_appeal_resolved", "reviewer_assigned", "committee_assigned", "staff_invited",
    "deadline_reminder",
}
VARIABLES = {"recipient_name", "scheme_title", "application_number", "portal_url"}
TOKEN = re.compile(r"\{\{([a-z_]+)\}\}")
APPROVAL = "notifications.approve_notification_template"


def validate(text):
    if set(TOKEN.findall(text)) - VARIABLES or any(character in TOKEN.sub("", text) for character in "{}"):
        raise APIError(400, "Use only recipient_name, scheme_title, application_number and portal_url placeholders.")


def render_custom(template, context):
    def fill(text):
        return TOKEN.sub(lambda match: context.get(match[1], ""), text)
    subject = " ".join(fill(template.subject).split())[:250]
    return subject, "<div>" + escape(fill(template.text)).replace("\n", "<br>") + "</div>"


def template_data(row):
    return {
        "id": str(row.pk), "name": row.name, "version": row.version, "subject": row.subject,
        "text": row.text, "status": row.status, "updatedAt": row.updated_at.isoformat(),
    }


def scoped_templates(request, *, lock=False):
    rows = NotificationTemplate.objects.filter(institution=institution(request))
    return rows.select_for_update() if lock else rows


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def templates(request):
    if request.method == "GET":
        return page(request, scoped_templates(request), template_data)
    body = json_object(request, allowed={"name", "subject", "text"})
    name, subject = text_value(body, "name", 64, required=True), text_value(body, "subject", 160, required=True)
    contents = text_value(body, "text", 4000, required=True)
    if name not in NAMES or any(ch in subject for ch in "\n\r"):
        raise APIError(400, "Choose a supported notice and provide a single-line subject.")
    validate(subject)
    validate(contents)
    with transaction.atomic():
        tenant = institution(request, lock=True)
        version = (scoped_templates(request).filter(name=name).aggregate(maximum=Max("version"))["maximum"] or 0) + 1
        row = NotificationTemplate.objects.create(
            institution=tenant, name=name, version=version, subject=subject, text=contents, author=request.portal_user,
        )
        audit(request, "notification.template_drafted", row.pk, name=name, version=version)
    return resource(row, template_data, status=201, location=f"/api/v1/admin/notification-templates/{row.pk}/")


@require_GET
@require_roles(Role.ADMIN)
def template_detail(request, template_id):
    return resource(get_object_or_404(scoped_templates(request), pk=template_id), template_data)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def template_transition(request, template_id):
    actor = request.portal_user
    require_permission(actor, APPROVAL)
    data = json_object(request, allowed={"action", "reason"})
    action = text_value(data, "action", 16, required=True)
    reason = text_value(data, "reason", 500, required=True)
    status = NotificationTemplate.Status
    with transaction.atomic():
        institution(request, lock=True)
        rows = scoped_templates(request, lock=True)
        row = get_object_or_404(rows, pk=template_id)
        require_revision(request, row)
        if row.author_id == actor.pk:
            raise APIError(403, "An independent approver is required.")
        if action == "PUBLISH" and row.status == status.DRAFT:
            active = rows.filter(name=row.name, status=status.PUBLISHED)
            if active.filter(version__gt=row.version).exists():
                raise APIError(409, "A newer approved version is already published.")
            active.update(status=status.SUPERSEDED, updated_at=timezone.now())
            row.status = status.PUBLISHED
        elif action == "RETIRE" and row.status == status.PUBLISHED:
            row.status = status.RETIRED
        else:
            raise APIError(409, "That template transition is unavailable.")
        row.approver = actor
        row.save(update_fields=["status", "approver", "updated_at"])
        audit(request, f"notification.template_{row.status.lower()}", row.pk, reason=reason, version=row.version)
    return resource(row, template_data)
