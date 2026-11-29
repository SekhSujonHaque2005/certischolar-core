"""Internal mail engine control endpoints and provider bounce webhook handlers."""
import base64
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

from .models import EmailOutbox
from .publisher import get_redis_client, replay_pending_outbox
from .state_machine import can_transition


def _is_authorized_engine(request) -> bool:
    expected = (getattr(settings, "INTERNAL_ENGINE_SECRET", "") or settings.CORE_INTERNAL_SECRET).strip()
    if not expected:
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

    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload"}, status=400)

    new_status = (data.get("status") or "").strip()
    if not new_status:
        return JsonResponse({"error": "status required"}, status=400)

    with transaction.atomic():
        row = EmailOutbox.objects.select_for_update().filter(id=outbox_id).first()
        if not row:
            return JsonResponse({"error": "Job not found"}, status=404)
        if can_transition(row.status, new_status):
            row.status = new_status
            row.provider_name = (data.get("provider") or row.provider_name)[:32]
            row.provider_message_id = (data.get("provider_message_id") or row.provider_message_id)[:255]
            row.failure_reason = data.get("reason") or row.failure_reason
            if data.get("attempt_count") is not None:
                try:
                    row.attempt_count = max(row.attempt_count, int(data["attempt_count"]))
                except (TypeError, ValueError):
                    pass
            if new_status == EmailOutbox.STATUS_ACCEPTED:
                row.accepted_at = timezone.now()
                row.scrub_secret()
            row.save()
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
    if not expected or not hmac.compare_digest(provided, expected):
        return JsonResponse({"error": "Forbidden"}, status=403)
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    event = data.get("event", "")
    msg_id = data.get("message-id", "")
    ts_event = str(data.get("ts_event") or data.get("date") or "")
    if msg_id:
        rdb = get_redis_client()
        if rdb is not None:
            nonce = f"certischolar:webhook:brevo:{msg_id}:{event}:{ts_event}"
            if not rdb.set(nonce, "1", nx=True, ex=86400):
                return JsonResponse({"duplicate": True})
    if event in {"hard_bounce", "complaint", "invalid_email"} and msg_id:
        EmailOutbox.objects.filter(provider_message_id=msg_id).update(
            status=EmailOutbox.STATUS_BOUNCED,
            failure_reason=f"Brevo webhook: {event}",
        )
    return JsonResponse({"ok": True})


@csrf_exempt
@require_POST
def resend_webhook(request):
    secret = getattr(settings, "RESEND_WEBHOOK_SECRET", "")
    svix_id = request.headers.get("svix-id", "")
    svix_ts = request.headers.get("svix-timestamp", "")
    svix_sig = request.headers.get("svix-signature", "")
    if not secret or not all([svix_id, svix_ts, svix_sig]):
        return JsonResponse({"error": "Forbidden"}, status=403)
    try:
        if abs(int(time.time()) - int(svix_ts)) > 300:
            return JsonResponse({"error": "Stale signature"}, status=403)
    except ValueError:
        return JsonResponse({"error": "Invalid timestamp"}, status=403)

    key_bytes = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{svix_id}.{svix_ts}.".encode("utf-8") + request.body
    expected_sig = base64.b64encode(hmac.new(key_bytes, signed, hashlib.sha256).digest()).decode("ascii")
    matched = any(
        hmac.compare_digest(expected_sig, part.split(",", 1)[1])
        for part in svix_sig.split(" ")
        if "," in part
    )
    if not matched:
        return JsonResponse({"error": "Invalid signature"}, status=403)

    data = json.loads(request.body.decode("utf-8") or "{}")
    event_type = data.get("type", "")
    msg_id = (data.get("data") or {}).get("email_id", "")
    if event_type in {"email.bounced", "email.complained"} and msg_id:
        EmailOutbox.objects.filter(provider_message_id=msg_id).update(
            status=EmailOutbox.STATUS_BOUNCED,
            failure_reason=f"Resend webhook: {event_type}",
        )
    return JsonResponse({"ok": True})


@csrf_exempt
@require_POST
@require_engine_secret
def trigger_outbox_replay(request):
    """Republish pending or stale outbox records after a Redis or worker outage."""
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        data = {}
    batch_size = max(1, min(int(data.get("batch_size") or 50), 200))
    stale_minutes = max(1, int(data.get("stale_minutes") or 2))
    summary = replay_pending_outbox(batch_size=batch_size, stale_minutes=stale_minutes)
    return JsonResponse(summary)
