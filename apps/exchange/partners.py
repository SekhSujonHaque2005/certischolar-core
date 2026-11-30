"""Independent partner approval and revocable local service credentials."""

import hashlib
import secrets
import uuid
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.workflow import command, complete_command
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.operations import audit, institution, require_permission, require_revision, resource
from certischolar.api import APIError, json_object, page, text_value

from .models import PartnerClient, PartnerKey

PASSPORT_FIELDS = {"schemeCode", "academicCycle", "awardBenefit", "issuedAt"}
PARTNER_PERMISSION = "exchange.approve_partner"


def require_sandbox():
    if not (settings.DEBUG and settings.PARTNER_EXCHANGE_SANDBOX):
        raise APIError(404, "The partner sandbox is unavailable.")


def sandbox_tenant(request, *, lock=False):
    require_sandbox()
    tenant = institution(request, lock=lock)
    if not tenant.sandbox_only:
        raise APIError(404, "The partner sandbox requires a synthetic test institution.")
    return tenant


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def fields_value(data):
    raw = data.get("fields")
    if not isinstance(raw, list) or not 1 <= len(raw) <= len(PASSPORT_FIELDS) or any(
        not isinstance(item, str) or item not in PASSPORT_FIELDS for item in raw
    ) or len(raw) != len(set(raw)):
        raise APIError(400, "Choose distinct fields from the contract's supported passport claims.")
    return sorted(raw)


def partner_data(row):
    return {
        "id": str(row.pk), "name": row.name, "contractReference": row.contract_reference, "fields": row.fields,
        "status": row.status, "mode": "SANDBOX", "updatedAt": row.updated_at.isoformat(),
    }


def partner_row(request, partner_id, *, lock=False):
    rows = PartnerClient.objects.filter(institution=sandbox_tenant(request))
    return get_object_or_404(rows.select_for_update() if lock else rows, pk=partner_id)


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def partner_clients(request):
    require_sandbox()
    if request.method == "GET":
        return page(request, PartnerClient.objects.filter(institution=sandbox_tenant(request)), partner_data)
    data = json_object(request, allowed={"name", "contract_reference", "fields"})
    name = text_value(data, "name", 160, required=True)
    contract = text_value(data, "contract_reference", 200, required=True)
    fields = fields_value(data)
    with transaction.atomic():
        tenant = sandbox_tenant(request, lock=True)
        record = command(request, "propose-partner", data)
        if record and record.resource_id:
            row = get_object_or_404(PartnerClient, institution=tenant, pk=record.resource_id)
        else:
            if PartnerClient.objects.filter(institution=tenant, name__iexact=name).exists():
                raise APIError(409, "This partner name is already in use.")
            row = PartnerClient.objects.create(
                institution=tenant, name=name, contract_reference=contract, fields=fields, proposed_by=request.portal_user,
            )
            audit(request, "partner.proposed", row.pk)
            complete_command(record, row.pk)
    return resource(row, partner_data, status=201, location=f"/api/v1/partners/clients/{row.pk}/")


@require_GET
@require_roles(Role.ADMIN)
def partner_client(request, partner_id):
    require_sandbox()
    return resource(partner_row(request, partner_id), partner_data)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def partner_transition(request, partner_id):
    require_sandbox()
    require_permission(request.portal_user, PARTNER_PERMISSION)
    data = json_object(request, allowed={"action", "reason"})
    action = text_value(data, "action", 16, required=True)
    reason = text_value(data, "reason", 500, required=True)
    if action not in {"APPROVE", "SUSPEND"}:
        raise APIError(400, "Choose APPROVE or SUSPEND.")
    with transaction.atomic():
        row = partner_row(request, partner_id, lock=True)
        require_revision(request, row)
        if action == "APPROVE" and row.status == PartnerClient.Status.PROPOSED:
            if row.proposed_by_id == request.portal_user.pk:
                raise APIError(403, "An independent partner approver is required.")
            row.status, row.approved_by = PartnerClient.Status.APPROVED, request.portal_user
        elif action == "SUSPEND" and row.status == PartnerClient.Status.APPROVED:
            row.status = PartnerClient.Status.SUSPENDED
            row.keys.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
        else:
            raise APIError(409, "That partner transition is unavailable.")
        row.save(update_fields=["status", "approved_by", "updated_at"])
        audit(request, f"partner.{action.lower()}", row.pk, reason=reason)
    return resource(row, partner_data)


def key_data(row):
    return {
        "id": str(row.pk), "label": row.label, "expiresAt": row.expires_at.isoformat(),
        "revokedAt": row.revoked_at.isoformat() if row.revoked_at else None,
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def partner_keys(request, partner_id):
    require_sandbox()
    require_permission(request.portal_user, PARTNER_PERMISSION)
    if request.method == "GET":
        return page(request, partner_row(request, partner_id).keys.all(), key_data)
    data = json_object(request, allowed={"label"})
    label = text_value(data, "label", 80, required=True)
    now = timezone.now()
    with transaction.atomic():
        partner = partner_row(request, partner_id, lock=True)
        if partner.status != PartnerClient.Status.APPROVED:
            raise APIError(409, "An approved partner is required.")
        if partner.keys.filter(revoked_at__isnull=True, expires_at__gt=now).count() >= 2:
            raise APIError(409, "Revoke an existing active key before minting another.")
        secret = secrets.token_urlsafe(32)
        key = partner.keys.create(label=label, digest=digest(secret), expires_at=now + timedelta(days=30))
        audit(request, "partner.key_issued", key.pk, partnerId=str(partner.pk))
    return JsonResponse({**key_data(key), "token": f"csps.{key.pk.hex}.{secret}"}, status=201)


@csrf_exempt
@require_http_methods(["DELETE"])
@require_roles(Role.ADMIN)
def partner_key(request, partner_id, key_id):
    require_sandbox()
    require_permission(request.portal_user, PARTNER_PERMISSION)
    data = json_object(request, allowed={"reason"})
    reason = text_value(data, "reason", 500, required=True)
    with transaction.atomic():
        partner = partner_row(request, partner_id, lock=True)
        row = get_object_or_404(partner.keys.select_for_update(), pk=key_id)
        if not row.revoked_at:
            row.revoked_at = timezone.now()
            row.save(update_fields=["revoked_at"])
            audit(request, "partner.key_revoked", row.pk, reason=reason, partnerId=str(partner.pk))
    return JsonResponse(key_data(row))


def partner_auth(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        require_sandbox()
        header = request.headers.get("Authorization", "")
        parts = header.removeprefix("Bearer ").split(".") if header.startswith("Bearer ") else []
        if len(parts) != 3 or parts[0] != "csps" or len(parts[1]) != 32 or len(parts[2]) != 43 or not header.isascii():
            raise APIError(401, "A valid partner sandbox key is required.")
        try:
            key_id = uuid.UUID(hex=parts[1])
        except ValueError:
            raise APIError(401, "A valid partner sandbox key is required.") from None
        key = PartnerKey.objects.filter(
            pk=key_id, revoked_at__isnull=True, expires_at__gt=timezone.now(), partner__status=PartnerClient.Status.APPROVED,
            partner__institution__active=True, partner__institution__sandbox_only=True,
        ).select_related("partner").first()
        if not key or not secrets.compare_digest(key.digest, digest(parts[2])):
            raise APIError(401, "A valid partner sandbox key is required.")
        request.partner_key = key
        return view(request, *args, **kwargs)
    return wrapped
