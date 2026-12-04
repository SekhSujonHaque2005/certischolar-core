"""Institution-scoped administration for portal clients."""

import secrets
from datetime import timedelta
from urllib.parse import quote

from django.core.exceptions import ValidationError
from django.conf import settings
from django.core.validators import validate_email, validate_slug
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.workflow import command, complete_command
from apps.identity.authentication import require_roles
from apps.identity.models import Role, User
from apps.notifications.models import EmailOutbox
from apps.notifications.publisher import queue_email_notification
from apps.schemes.models import ScholarshipScheme
from certischolar.api import APIError, json_object, page, text_value, uuid_value

from .models import AcademicCycle, Department, InstitutionEvent, StaffInvitation
from .operations import audit, date_value, institution, require_permission, require_revision, resource

MANAGED_ROLES = (Role.REVIEWER, Role.COMMITTEE)
STAFF_PERMISSION = "institutions.manage_staff"


def slug(data, name, limit):
    value = text_value(data, name, limit, required=True)
    try:
        validate_slug(value)
    except ValidationError:
        raise APIError(400, f"{name} must contain only letters, digits, hyphens or underscores.") from None
    return value.lower()


def institution_data(row):
    return {"id": row.pk, "name": row.name, "active": row.active, "updatedAt": row.updated_at.isoformat()}


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_roles(Role.ADMIN)
def institution_settings(request):
    if request.method == "GET":
        return resource(institution(request), institution_data)
    payload = json_object(request, allowed={"name"})
    name = text_value(payload, "name", 160, required=True)
    with transaction.atomic():
        row = institution(request, lock=True)
        require_revision(request, row)
        if row.name != name:
            before = row.name
            row.name = name
            row.save(update_fields=["name", "updated_at"])
            audit(request, "institution.renamed", row.pk, before=before, after=name)
    return resource(row, institution_data)


def invite_data(row, *, include_code: bool = False):
    data = {
        "id": str(row.pk), "email": row.email, "role": row.role,
        "status": "ACCEPTED" if row.accepted_by_id else "REVOKED" if row.closed_at else
        "EXPIRED" if row.expires_at <= timezone.now() else "PENDING",
        "expiresAt": row.expires_at.isoformat(),
        "hasVerificationCode": bool(row.invite_code),
    }
    if include_code and row.invite_code:
        data["inviteCode"] = row.invite_code
    return data


def _queue_staff_invite_email(invited: StaffInvitation, tenant_name: str) -> None:
    auth_base = (getattr(settings, "AUTH_PORTAL_ISSUER", "") or "https://auth.certischolar.company").strip().rstrip("/")
    activation_url = (
        f"{auth_base}/accept-invitation?portal=staff"
        f"&email={quote(invited.email)}&code={quote(invited.invite_code)}"
    )
    queue_email_notification(
        to_email=invited.email,
        template_name="staff_invited",
        recipient_name=invited.role.title(),
        scheme_title=tenant_name,
        app_number=invited.invite_code,
        portal_url=activation_url,
        tenant_id=invited.institution_id,
        priority=EmailOutbox.PRIORITY_CRITICAL,
    )


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def invitations(request):
    actor = request.portal_user
    require_permission(actor, STAFF_PERMISSION)
    if request.method == "GET":
        return page(request, StaffInvitation.objects.filter(institution=institution(request)), invite_data)
    payload = json_object(request, allowed={"email", "role", "reason"})
    email = text_value(payload, "email", 254, required=True).lower()
    role = text_value(payload, "role", 24, required=True)
    reason = text_value(payload, "reason", 500, required=True)
    try:
        validate_email(email)
    except ValidationError:
        raise APIError(400, "Enter a valid email address.") from None
    if role not in MANAGED_ROLES:
        raise APIError(400, "Choose reviewer or committee.")
    with transaction.atomic():
        tenant = institution(request, lock=True)
        row = command(request, "staff-invite", {"email": email, "role": role, "reason": reason})
        if row and row.resource_id:
            invited = get_object_or_404(StaffInvitation, pk=row.resource_id, institution=tenant)
        else:
            if User.objects.filter(email=email).exists():
                raise APIError(409, "An account already exists for this email address.")
            open_invitations = StaffInvitation.objects.filter(institution=tenant, email=email, closed_at__isnull=True)
            now = timezone.now()
            if open_invitations.filter(expires_at__gt=now).exists():
                raise APIError(409, "An active invitation already exists for this address.")
            open_invitations.filter(expires_at__lte=now).update(closed_at=now)
            code = secrets.token_hex(4).upper()
            invited = StaffInvitation.objects.create(
                institution=tenant, email=email, role=role, invite_code=code,
                invited_by=actor, expires_at=now + timedelta(days=7),
            )
            audit(request, "staff.invited", invited.pk, reason=reason, role=role)
            _queue_staff_invite_email(invited, tenant.name)
            complete_command(row, invited.pk)
    return JsonResponse(invite_data(invited, include_code=True), status=201)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def resend_invitation(request, invitation_id):
    actor = request.portal_user
    require_permission(actor, STAFF_PERMISSION)
    json_object(request, allowed=set(), empty=True)
    with transaction.atomic():
        tenant = institution(request, lock=True)
        row = get_object_or_404(StaffInvitation.objects.select_for_update(), institution=tenant, pk=invitation_id)
        if row.accepted_by_id:
            raise APIError(409, "This invitation has already been accepted.")
        if row.closed_at is not None:
            raise APIError(409, "Revoked invitations cannot be re-sent. Create a new invitation.")
        now = timezone.now()
        if not row.invite_code:
            row.invite_code = secrets.token_hex(4).upper()
        if row.expires_at <= now:
            row.expires_at = now + timedelta(days=7)
        row.save(update_fields=["invite_code", "expires_at"])
        audit(request, "staff.invitation_resent", row.pk, role=row.role)
        _queue_staff_invite_email(row, tenant.name)
    return JsonResponse({**invite_data(row, include_code=True), "emailQueued": True})


@csrf_exempt
@require_http_methods(["DELETE"])
@require_roles(Role.ADMIN)
def invitation(request, invitation_id):
    require_permission(request.portal_user, STAFF_PERMISSION)
    payload = json_object(request, allowed={"reason"})
    reason = text_value(payload, "reason", 500, required=True)
    with transaction.atomic():
        tenant = institution(request, lock=True)
        row = get_object_or_404(StaffInvitation.objects.select_for_update(), institution=tenant, pk=invitation_id)
        if row.accepted_by_id:
            raise APIError(409, "Revoke the staff account access for an accepted invitation.")
        if row.closed_at is None:
            row.closed_at = timezone.now()
            row.save(update_fields=["closed_at"])
            audit(request, "staff.invitation_revoked", row.pk, reason=reason)
    return JsonResponse(invite_data(row))


def staff_data(user):
    return {
        "id": str(user.pk), "email": user.email, "name": user.full_name, "role": user.role,
        "active": user.is_active, "updatedAt": user.updated_at.isoformat(),
    }


def staff_rows(request):
    return User.objects.filter(tenant_id=institution(request).pk, role__in=(*MANAGED_ROLES, Role.ADMIN))


@require_GET
@require_roles(Role.ADMIN)
def staff(request):
    require_permission(request.portal_user, STAFF_PERMISSION)
    rows = staff_rows(request).order_by("email", "pk")
    if search := text_value(request.GET, "search", 120):
        rows = rows.filter(email__icontains=search) | rows.filter(full_name__icontains=search)
    return page(request, rows, staff_data)


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_roles(Role.ADMIN)
def staff_detail(request, user_id):
    require_permission(request.portal_user, STAFF_PERMISSION)
    if request.method == "GET":
        return resource(get_object_or_404(staff_rows(request), pk=user_id), staff_data)
    payload = json_object(request, allowed={"active", "reason"})
    reason = text_value(payload, "reason", 500, required=True)
    active = payload.get("active")
    if type(active) is not bool:
        raise APIError(400, "active must be a boolean.")
    with transaction.atomic():
        user = get_object_or_404(staff_rows(request).select_for_update(), pk=user_id)
        if user.pk == request.portal_user.pk or user.role == Role.ADMIN or user.is_staff or user.is_superuser:
            raise APIError(403, "Institutional staff controls cannot change privileged platform accounts.")
        require_revision(request, user)
        if user.is_active != active:
            user.is_active = active
            user.session_revoked_before = timezone.now()
            user.save(update_fields=["is_active", "session_revoked_before", "updated_at"])
            audit(request, "staff.access_changed", user.pk, reason=reason, active=active)
    return resource(user, staff_data)


def department_data(row):
    return {
        "id": str(row.pk), "code": row.code, "name": row.name,
        "parentId": str(row.parent_id) if row.parent_id else None, "updatedAt": row.updated_at.isoformat(),
    }


def cycle_data(row):
    return {
        "id": str(row.pk), "code": row.code, "startsOn": row.starts_on.isoformat(),
        "endsOn": row.ends_on.isoformat(), "updatedAt": row.updated_at.isoformat(),
    }


def configuration_values(model, tenant, data, current=None):
    code = slug(data, "code", model._meta.get_field("code").max_length)
    rows = model.objects.filter(institution=tenant)
    if rows.filter(code=code).exclude(pk=current.pk if current else None).exists():
        raise APIError(409, "This code is already in use.")
    if model is AcademicCycle:
        start, end = date_value(data.get("starts_on"), "starts_on"), date_value(data.get("ends_on"), "ends_on")
        if end < start:
            raise APIError(400, "ends_on must be on or after starts_on.")
        return {"code": code, "starts_on": start, "ends_on": end}
    parent = None
    if data.get("parent_id") is not None:
        parent = get_object_or_404(rows, pk=uuid_value(data["parent_id"], "parent_id"))
        ancestor = parent
        while ancestor is not None:
            if current and ancestor.pk == current.pk:
                raise APIError(409, "The department hierarchy cannot contain a cycle.")
            ancestor = ancestor.parent
    return {"code": code, "name": text_value(data, "name", 160, required=True), "parent": parent}


def configuration(request, model, label, serialize, allowed, item_id):
    if request.method == "GET":
        rows = model.objects.filter(institution=institution(request))
        if item_id is None:
            return page(request, rows, serialize)
        return resource(get_object_or_404(rows, pk=item_id), serialize)
    payload = json_object(request, allowed=allowed)
    with transaction.atomic():
        tenant = institution(request, lock=True)
        rows = model.objects.filter(institution=tenant)
        if item_id is None:
            pending = command(request, f"institution-{label}-create", payload)
            if pending and pending.resource_id:
                row = get_object_or_404(rows, pk=pending.resource_id)
            else:
                row = rows.create(institution=tenant, **configuration_values(model, tenant, payload))
                audit(request, f"institution.{label}_created", row.pk, after=serialize(row))
                complete_command(pending, row.pk)
            return resource(row, serialize, status=201, location=f"/api/v1/admin/{label}/{row.pk}/")
        row = get_object_or_404(rows.select_for_update(), pk=item_id)
        require_revision(request, row)
        before = serialize(row)
        values = configuration_values(model, tenant, payload, row)
        if model is AcademicCycle:
            schemes = ScholarshipScheme.objects.filter(institution=tenant, academic_cycle=row.code)
            if values["code"] != row.code and schemes.exists():
                raise APIError(409, "The code of a cycle used by a scheme is fixed.")
            if (values["starts_on"], values["ends_on"]) != (row.starts_on, row.ends_on) and schemes.filter(
                Q(deadline__lt=values["starts_on"]) | Q(deadline__gt=values["ends_on"])
            ).exists():
                raise APIError(409, "The academic cycle must include its scholarship deadlines.")
        for key, value in values.items():
            setattr(row, key, value)
        row.save(update_fields=[*values, "updated_at"])
        audit(request, f"institution.{label}_updated", row.pk, before=before, after=serialize(row))
    return resource(row, serialize)


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def department_collection(request):
    return configuration(request, Department, "departments", department_data, {"code", "name", "parent_id"}, None)


@csrf_exempt
@require_http_methods(["GET", "PUT"])
@require_roles(Role.ADMIN)
def department_detail(request, item_id):
    return configuration(request, Department, "departments", department_data, {"code", "name", "parent_id"}, item_id)


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def cycle_collection(request):
    return configuration(request, AcademicCycle, "academic-cycles", cycle_data, {"code", "starts_on", "ends_on"}, None)


@csrf_exempt
@require_http_methods(["GET", "PUT"])
@require_roles(Role.ADMIN)
def cycle_detail(request, item_id):
    return configuration(request, AcademicCycle, "academic-cycles", cycle_data, {"code", "starts_on", "ends_on"}, item_id)


@require_GET
@require_roles(Role.ADMIN)
def audit_events(request):
    require_permission(request.portal_user, "institutions.export_institution_audit")
    rows = InstitutionEvent.objects.filter(institution=institution(request))
    if kind := text_value(request.GET, "kind", 64):
        rows = rows.filter(kind=kind)
    return page(request, rows, lambda row: {
        "id": str(row.pk), "kind": row.kind, "resourceId": row.resource_id,
        "actorId": str(row.actor_id) if row.actor_id else None, "reason": row.reason,
        "details": row.details, "requestId": row.request_id, "createdAt": row.created_at.isoformat(),
    })
