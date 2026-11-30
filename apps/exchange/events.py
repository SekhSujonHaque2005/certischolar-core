"""Durable, signed partner event delivery in the synthetic conformance sandbox."""

import base64
import hashlib
import hmac
import json
import secrets

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.operations import audit, require_permission
from certischolar.api import APIError, json_object, page, text_value

from .models import PartnerClient, PartnerKey, SandboxEventDelivery, SandboxPartnerEvent
from .partners import PARTNER_PERMISSION, partner_auth, partner_row

EVENT_TYPES = {"referral.delivered", "referral.acknowledged", "referral.closed", "consent.revoked"}


def vault():
    domain_key = hashlib.sha256(("certischolar/sandbox-webhook/v1:" + settings.SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(domain_key))


def notify_partner(referral, kind):
    partner = referral.consent.partner
    if partner.status != PartnerClient.Status.APPROVED:
        return
    subscription = partner.subscriptions.filter(revoked_at__isnull=True).first()
    if subscription and kind in subscription.event_types:
        subscription.events.get_or_create(referral=referral, event_type=kind)


def subscription_data(row):
    return {
        "id": str(row.pk), "eventTypes": row.event_types, "mode": "SANDBOX", "createdAt": row.created_at.isoformat(),
        "revokedAt": row.revoked_at.isoformat() if row.revoked_at else None,
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def subscriptions(request, partner_id):
    require_permission(request.portal_user, PARTNER_PERMISSION)
    if request.method == "GET":
        return page(request, partner_row(request, partner_id).subscriptions.all(), subscription_data)
    body = json_object(request, allowed={"event_types"})
    kinds = body.get("event_types")
    if (
        not isinstance(kinds, list) or not 1 <= len(kinds) <= 4 or any(not isinstance(kind, str) or kind not in EVENT_TYPES for kind in kinds)
        or len(kinds) != len(set(kinds))
    ):
        raise APIError(400, "Choose distinct supported event types.")
    with transaction.atomic():
        partner = partner_row(request, partner_id, lock=True)
        if partner.status != PartnerClient.Status.APPROVED or partner.subscriptions.filter(revoked_at__isnull=True).exists():
            raise APIError(409, "An approved partner may have one active sandbox subscription.")
        secret = secrets.token_urlsafe(32)
        row = partner.subscriptions.create(event_types=sorted(kinds), encrypted_signing_key=vault().encrypt(secret.encode()).decode())
        audit(request, "partner.webhook_subscribed", row.pk, partnerId=str(partner.pk))
    return JsonResponse({**subscription_data(row), "signingSecret": secret}, status=201)


@csrf_exempt
@require_http_methods(["DELETE"])
@require_roles(Role.ADMIN)
def revoke_subscription(request, partner_id, subscription_id):
    require_permission(request.portal_user, PARTNER_PERMISSION)
    body = json_object(request, allowed={"reason"})
    reason = text_value(body, "reason", 500, required=True)
    with transaction.atomic():
        partner = partner_row(request, partner_id, lock=True)
        row = get_object_or_404(partner.subscriptions.select_for_update(), pk=subscription_id)
        if row.revoked_at is None:
            row.revoked_at, row.encrypted_signing_key = timezone.now(), ""
            row.save(update_fields=["revoked_at", "encrypted_signing_key"])
            audit(request, "partner.webhook_revoked", row.pk, reason=reason, partnerId=str(partner.pk))
    return JsonResponse(subscription_data(row))


def event_data(row):
    return {
        "id": str(row.pk), "referralId": str(row.referral_id), "eventType": row.event_type,
        "createdAt": row.created_at.isoformat(), "mode": "SANDBOX",
    }


def active_events(request):
    return SandboxPartnerEvent.objects.filter(
        subscription__partner_id=request.partner_key.partner_id, subscription__revoked_at__isnull=True,
    )


@require_GET
@partner_auth
def pending_events(request):
    return page(request, active_events(request).filter(acknowledged_at__isnull=True), event_data)


def lock_event(request, event_id):
    partner = PartnerClient.objects.select_for_update().get(pk=request.partner_key.partner_id)
    valid_key = PartnerKey.objects.filter(pk=request.partner_key.pk, revoked_at__isnull=True, expires_at__gt=timezone.now())
    if partner.status != PartnerClient.Status.APPROVED or not valid_key.exists():
        raise APIError(401, "The subscriber credential is no longer active.")
    return get_object_or_404(active_events(request).select_for_update(of=("self",)).select_related("subscription"), pk=event_id)


@csrf_exempt
@require_POST
@partner_auth
def deliver_event(request, event_id):
    json_object(request, allowed=set(), empty=True)
    with transaction.atomic():
        row = lock_event(request, event_id)
        if row.acknowledged_at or row.deliveries.count() >= 10:
            raise APIError(409, "This webhook event has been acknowledged or reached its retry limit.")
        try:
            key = vault().decrypt(row.subscription.encrypted_signing_key.encode())
        except InvalidToken:
            raise APIError(503, "Rotate the sandbox subscription signing key.") from None
        timestamp = str(int(timezone.now().timestamp()))
        payload = json.dumps(event_data(row), sort_keys=True, separators=(",", ":")).encode()
        signature = hmac.new(key, timestamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
        SandboxEventDelivery.objects.create(
            event=row, partner_key=request.partner_key, request_id=request.request_id,
            payload_digest=hashlib.sha256(payload).hexdigest(),
        )
    return HttpResponse(payload, content_type="application/json", headers={
        "X-CertiScholar-Timestamp": timestamp, "X-CertiScholar-Signature": "v1=" + signature,
    })


@csrf_exempt
@require_POST
@partner_auth
def acknowledge_event(request, event_id):
    json_object(request, allowed=set(), empty=True)
    with transaction.atomic():
        row = lock_event(request, event_id)
        if not row.deliveries.exists():
            raise APIError(409, "Read a signed delivery before acknowledging it.")
        if not row.acknowledged_at:
            row.acknowledged_at = timezone.now()
            row.save(update_fields=["acknowledged_at"])
    return JsonResponse({**event_data(row), "acknowledged": True})


@require_GET
@require_roles(Role.ADMIN)
def event_deliveries(request, partner_id):
    require_permission(request.portal_user, PARTNER_PERMISSION)
    partner = partner_row(request, partner_id)
    rows = SandboxEventDelivery.objects.filter(event__subscription__partner=partner)
    return page(request, rows, lambda row: {
        "id": str(row.pk), "eventId": str(row.event_id), "payloadDigest": row.payload_digest,
        "requestId": row.request_id, "createdAt": row.created_at.isoformat(),
    })
