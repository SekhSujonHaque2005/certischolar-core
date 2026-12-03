"""Internal mail engine control endpoints and provider bounce webhook handlers."""
import base64
import binascii
import hashlib
import hmac
import json
import time
from functools import wraps

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from certischolar.api import APIError, json_object, text_value

from .models import EmailOutbox
from .publisher import replay_pending_outbox
from .receipts import apply_receipts, reconcile_receipts, record_receipt
from .state_machine import can_transition


def _is_authorized_engine(request) -> bool:
    expected = settings.INTERNAL_ENGINE_SECRET
    if not expected or expected == settings.CORE_INTERNAL_SECRET:
        import logging
        logging.getLogger("certischolar.api").warning(
            "Notify engine rejected: INTERNAL_ENGINE_SECRET must be set and distinct from CORE_INTERNAL_SECRET."
        )
        return False
    provided = request.headers.get("X-Internal-Engine-Secret", "") or request.headers.get("X-Internal-Secret", "")
    return bool(provided) and hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def require_engine_secret(view_fn):
    @wraps(view_fn)
    def wrapped(request, *args, **kwargs):
        if not _is_authorized_engine(request):
            return JsonResponse({"error": "Unauthorized"}, status=401)
        return view_fn(request, *args, **kwargs)

    return wrapped


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_engine_secret
def job_status(request, outbox_id):
    if request.method == "GET":
        row = EmailOutbox.objects.filter(id=outbox_id).first()
        if not row:
            return JsonResponse({"error": "Job not found"}, status=404)
        return JsonResponse(
            {
                "outbox_id": str(row.id),
                "status": row.status,
                "is_terminal": row.is_terminal(),
                "attempt_count": row.attempt_count,
            }
        )

    data = json_object(request, allowed={"status", "provider", "provider_message_id", "reason", "attempt_count"})
    new_status = text_value(data, "status", 20, required=True)
    if new_status not in {
        EmailOutbox.STATUS_IN_FLIGHT, EmailOutbox.STATUS_RETRYING, EmailOutbox.STATUS_ACCEPTED,
        EmailOutbox.STATUS_FAILED, EmailOutbox.STATUS_DEAD_LETTERED,
    }:
        raise APIError(400, "Unsupported engine status.")
    provider = text_value(data, "provider", 32)
    message_id = text_value(data, "provider_message_id", 255)
    reason = text_value(data, "reason", 1000)
    attempt = data.get("attempt_count")
    if attempt is not None and (type(attempt) is not int or not 0 <= attempt <= 2_147_483_647):
        return JsonResponse({"error": "attempt_count must be a non-negative integer"}, status=400)

    with transaction.atomic():
        row = EmailOutbox.objects.select_for_update().filter(id=outbox_id).first()
        if not row:
            return JsonResponse({"error": "Job not found"}, status=404)
        earlier_attempt = attempt is not None and attempt < row.attempt_count
        late_retry = (
            attempt == row.attempt_count
            and row.status == EmailOutbox.STATUS_IN_FLIGHT
            and new_status == EmailOutbox.STATUS_RETRYING
        )
        if not earlier_attempt and not late_retry and can_transition(row.status, new_status):
            row.status = new_status
            row.provider_name = provider or row.provider_name
            row.provider_message_id = message_id or row.provider_message_id
            row.failure_reason = reason or row.failure_reason
            if attempt is not None:
                row.attempt_count = attempt
            if new_status == EmailOutbox.STATUS_ACCEPTED:
                row.accepted_at = timezone.now()
            if row.is_terminal():
                row.encrypted_secret = None
            row.save()
        apply_receipts(row)
    return JsonResponse({"outbox_id": str(row.id), "status": row.status})


@require_GET
@require_engine_secret
def hydrate_secret(request, outbox_id):
    row = EmailOutbox.objects.filter(id=outbox_id).first()
    if not row:
        return JsonResponse({"error": "Not found"}, status=404)
    if row.is_terminal():
        return JsonResponse({"status": row.status, "is_terminal": True}, status=409)
    if row.expires_at and timezone.now() > row.expires_at:
        return JsonResponse({"error": "Secret expired", "is_expired": True}, status=410)
    secret = row.get_secret()
    if not secret:
        return JsonResponse({"error": "Secret scrubbed or missing"}, status=404)
    return JsonResponse({"outbox_id": str(row.id), "secret": secret, "status": row.status})


@require_GET
@require_engine_secret
def recover_payload(request, outbox_id):
    row = EmailOutbox.objects.filter(id=outbox_id).first()
    if not row:
        return JsonResponse({"error": "Job not found"}, status=404)
    if row.is_terminal():
        return JsonResponse({"is_terminal": True}, status=409)
    return JsonResponse(
        {
            "outbox_id": str(row.id),
            "to": row.to_email,
            "template": row.template_name,
            "subject": row.context_json.get("subject", ""),
            "html_body": row.context_json.get("html_body", ""),
            "priority": row.priority,
            "attempt_count": row.attempt_count,
        }
    )


@csrf_exempt
@require_POST
def brevo_webhook(request):
    expected = getattr(settings, "BREVO_WEBHOOK_SECRET", "")
    provided = request.headers.get("X-Webhook-Secret", "")
    if not provided:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            provided = auth_header[7:].strip()
    if not expected or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return JsonResponse({"error": "Forbidden"}, status=403)
    data = webhook_data(webhook_body(request))
    event_type = text_value(data, "event", 64, required=True)
    outcomes = {
        "delivered": EmailOutbox.STATUS_DELIVERED,
        "hard_bounce": EmailOutbox.STATUS_BOUNCED,
        "complaint": EmailOutbox.STATUS_BOUNCED,
        "invalid_email": EmailOutbox.STATUS_BOUNCED,
    }
    if event_type not in outcomes:
        return JsonResponse({"ok": True})
    msg_id = text_value(data, "message-id", 255, required=True)
    event_id = hashlib.sha256(f"{msg_id}:{event_type}".encode()).hexdigest()
    return receipt_response("brevo", event_id, msg_id, outcomes[event_type])


@csrf_exempt
@require_POST
def resend_webhook(request):
    secret = getattr(settings, "RESEND_WEBHOOK_SECRET", "")
    svix_id = request.headers.get("svix-id", "")
    svix_ts = request.headers.get("svix-timestamp", "")
    svix_sig = request.headers.get("svix-signature", "")
    if not secret or not all([svix_id, svix_ts, svix_sig]) or len(svix_id) > 128 or len(svix_sig) > 4096:
        return JsonResponse({"error": "Forbidden"}, status=403)
    try:
        if abs(int(time.time()) - int(svix_ts)) > 300:
            return JsonResponse({"error": "Stale signature"}, status=403)
    except ValueError:
        return JsonResponse({"error": "Invalid timestamp"}, status=403)

    try:
        key_bytes = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except (ValueError, binascii.Error):
        raise APIError(503, "Webhook verification is unavailable.") from None
    body = webhook_body(request)
    signed = f"{svix_id}.{svix_ts}.".encode("utf-8") + body
    expected_sig = base64.b64encode(hmac.new(key_bytes, signed, hashlib.sha256).digest()).decode("ascii")
    matched = any(
        hmac.compare_digest(expected_sig.encode("ascii"), part[3:].encode("utf-8"))
        for part in svix_sig.split(" ")
        if part.startswith("v1,")
    )
    if not matched:
        return JsonResponse({"error": "Invalid signature"}, status=403)

    data = webhook_data(body)
    event_type = text_value(data, "type", 64, required=True)
    outcomes = {
        "email.delivered": EmailOutbox.STATUS_DELIVERED,
        "email.bounced": EmailOutbox.STATUS_BOUNCED,
        "email.complained": EmailOutbox.STATUS_BOUNCED,
    }
    if event_type not in outcomes:
        return JsonResponse({"ok": True})
    details = data.get("data")
    if not isinstance(details, dict):
        raise APIError(400, "Webhook data must be an object.")
    msg_id = text_value(details, "email_id", 255, required=True)
    return receipt_response("resend", svix_id, msg_id, outcomes[event_type])


def webhook_body(request):
    if request.content_type != "application/json":
        raise APIError(415, "Content-Type must be application/json.")
    body = request.body
    if len(body) > 64 * 1024:
        raise APIError(413, "Webhook bodies are limited to 64 KiB.")
    return body


def webhook_data(body):
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise APIError(400, "Invalid webhook JSON.") from None
    if not isinstance(data, dict):
        raise APIError(400, "Webhook JSON must be an object.")
    return data


def receipt_response(provider, event_id, message_id, outcome):
    recorded = record_receipt(provider, event_id, message_id, outcome)
    return JsonResponse({"ok": True, "duplicate": not recorded})


@csrf_exempt
@require_POST
@require_engine_secret
def trigger_outbox_replay(request):
    """Republish pending or stale outbox records after a Redis or worker outage."""
    data = json_object(request, allowed={"batch_size", "stale_minutes"}, empty=True)
    batch_size, stale_minutes = data.get("batch_size", 50), data.get("stale_minutes", 2)
    if type(batch_size) is not int or not 1 <= batch_size <= 200:
        raise APIError(400, "batch_size must be an integer between 1 and 200.")
    if type(stale_minutes) is not int or not 1 <= stale_minutes <= 1440:
        raise APIError(400, "stale_minutes must be an integer between 1 and 1440.")
    summary = replay_pending_outbox(batch_size=batch_size, stale_minutes=stale_minutes)
    summary["receiptsReconciled"] = reconcile_receipts(batch_size)
    return JsonResponse(summary)
