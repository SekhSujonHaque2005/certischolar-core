"""Transactional email template rendering, Redis Stream outbox publisher, and direct fallback."""
import base64
import html
import json
import logging
import urllib.error
import urllib.request
from datetime import timedelta

import redis
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import EmailOutbox, NotificationTemplate
from .templates import NAMES, render_custom

logger = logging.getLogger(__name__)

_redis_client = None


def get_redis_client():
    global _redis_client
    redis_url = (getattr(settings, "NOTIFY_REDIS_URL", "") or "").strip()
    if not redis_url:
        return None
    if _redis_client is None:
        _redis_client = redis.Redis.from_url(redis_url, decode_responses=True, socket_timeout=3)
    return _redis_client


def render_template(template_name: str, recipient_name: str = "", scheme_title: str = "", app_number: str = "", portal_url: str = "") -> tuple[str, str]:
    """Render SRS FR-10.1 privacy-compliant notification templates (no marks, income, or Aadhaar)."""
    name = html.escape((recipient_name or "Scholar").strip())
    scheme = html.escape((scheme_title or "CertiScholar Scholarship").strip())
    app_no = html.escape((app_number or "").strip())
    link = html.escape((portal_url or "https://certischolar.company").strip())

    def wrap(title: str, lead: str, body: str) -> str:
        return (
            '<div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;color:#16171b;line-height:1.55;">'
            f'<h2 style="margin-bottom:8px;">{title}</h2>'
            f"<p>Hello {name},</p>"
            f"<p>{lead}</p>"
            f"{body}"
            '<p style="margin-top:20px;font-size:12px;color:#5d5d63;">CertiScholar Institutional Scholarship Platform &bull; Lovely Professional University</p>'
            "</div>"
        )

    if template_name == "password_reset":
        subject = "Your CertiScholar password recovery code"
        html_body = wrap(
            "Password Recovery Code",
            "Use this 6-digit recovery code within 10 minutes to reset your password:",
            '<p style="font-size:28px;font-weight:700;letter-spacing:6px;background:#f7f7f7;padding:14px 18px;border-radius:10px;display:inline-block;">{{OTP_PLACEHOLDER}}</p>',
        )
        return subject, html_body

    if template_name == "application_submitted":
        subject = f"Application received: {app_number or scheme_title}"
        html_body = wrap(
            "Scholarship Application Received",
            f"Your application <strong>{app_no}</strong> for <strong>{scheme}</strong> has been recorded.",
            f'<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">Track Verification Status</a></p>',
        )
        return subject, html_body

    if template_name == "needs_reupload":
        subject = f"Document update requested: {app_number or scheme_title}"
        html_body = wrap(
            "Updated Document Required",
            f"A verification officer requested a clearer upload for application <strong>{app_no}</strong> ({scheme}).",
            f'<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">Open Student Portal</a></p>',
        )
        return subject, html_body

    if template_name == "staff_invited":
        code_block = (
            f'<p style="font-size:24px;font-weight:700;letter-spacing:4px;background:#f7f7f7;padding:12px 16px;border-radius:10px;display:inline-block;">{app_no}</p>'
            if app_no else ""
        )
        role_hint = f" as <strong>{name}</strong>" if recipient_name else ""
        html_body = wrap(
            "Institutional Staff Invitation",
            f"{scheme} has invited you{role_hint} to join the CertiScholar university workspace. Use this verification code on the activation screen:",
            f'{code_block}<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">Activate Staff Account</a></p>',
        )
        return "You are invited to CertiScholar Staff Portal", html_body

    if template_name in {"reviewer_assigned", "committee_assigned"}:
        title, lead = {
            "reviewer_assigned": ("Document review task", f"Application <strong>{app_no}</strong> is assigned to your review queue."),
            "committee_assigned": ("Committee review task", f"Application <strong>{app_no}</strong> is ready for your committee review."),
        }[template_name]
        return title, wrap(title, lead, f'<p><a href="{link}">Open CertiScholar</a></p>')

    if template_name == "scholar_passport_issued":
        subject = f"Scholarship approved: {scheme_title}"
        html_body = wrap(
            "Scholar Passport Issued",
            f"The Scholarship Committee approved your application <strong>{app_no}</strong> for <strong>{scheme}</strong>.",
            f'<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">View Your Scholar Passport</a></p>',
        )
        return subject, html_body

    if template_name == "deadline_reminder":
        title = "Upcoming scholarship deadline"
        return title, wrap(title, f"The deadline for <strong>{scheme}</strong> is approaching.",
                           f'<p><a href="{link}">Open your scholarship workspace</a></p>')

    if template_name == "onboarding_reupload":
        subject = "Action required: Re-upload your CertiScholar verification document"
        note_html = f'<p style="background:#f7f7f7;padding:12px 14px;border-radius:8px;"><strong>Administrator note:</strong> {scheme}</p>' if scheme_title else ""
        html_body = wrap(
            "Document Re-upload Access Granted",
            "An institutional administrator reviewed your verification submission and unlocked document re-upload for your account.",
            f'{note_html}<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">Re-upload Verification Document</a></p>',
        )
        return subject, html_body

    if template_name == "onboarding_approved":
        subject = "Account approved: CertiScholar verification complete"
        html_body = wrap(
            "Verification Approved",
            "Your institutional verification is approved. Scholarship applications and portal workflows are now unlocked.",
            f'<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">Open CertiScholar Portal</a></p>',
        )
        return subject, html_body

    if template_name == "onboarding_rejected":
        subject = "CertiScholar onboarding verification update"
        note_html = f'<p style="background:#f7f7f7;padding:12px 14px;border-radius:8px;"><strong>Details:</strong> {scheme}</p>' if scheme_title else ""
        html_body = wrap(
            "Verification Not Approved",
            "Your onboarding verification could not be approved in its current state.",
            f'{note_html}<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">View Verification Status</a></p>',
        )
        return subject, html_body

    if template_name == "onboarding_submitted":
        subject = f"Onboarding upload awaiting review: {scheme_title or 'New submission'}"
        html_body = wrap(
            "New Verification Submission",
            f"An account (<strong>{scheme}</strong>) uploaded an onboarding document awaiting administrator verification.",
            f'<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">Open Verification Queue</a></p>',
        )
        return subject, html_body

    subject = f"CertiScholar update: {scheme_title or 'Portal Notification'}"
    html_body = wrap(
        "Portal Update",
        "There is a new status update waiting in your CertiScholar portal.",
        f'<p><a href="{link}" style="color:#ff5a2b;font-weight:600;">Open CertiScholar</a></p>',
    )
    return subject, html_body


def publish_outbox_to_stream(outbox_id) -> bool:
    row = EmailOutbox.objects.filter(id=outbox_id).first()
    if not row or row.is_terminal():
        return False

    client = get_redis_client()
    if client is None:
        return False

    stream_name = getattr(settings, "NOTIFY_DISPATCH_STREAM", "certischolar:notify:dispatch")
    payload = {
        "outbox_id": str(row.id),
        "to": row.to_email,
        "template": row.template_name,
        "subject": row.context_json.get("subject", ""),
        "html_body": row.context_json.get("html_body", ""),
        "priority": row.priority,
        "attempt": str(row.attempt_count),
    }
    try:
        client.xadd(stream_name, payload)
        now = timezone.now()
        EmailOutbox.objects.filter(
            id=row.id, updated_at=row.updated_at, status=row.status, attempt_count=row.attempt_count
        ).update(
            status=EmailOutbox.STATUS_PUBLISHED, last_published_at=now, updated_at=now
        )
        return True
    except Exception as exc:
        logger.warning("Could not publish outbox %s to Redis stream: %s", outbox_id, exc)
        return False


def _post_provider_json(url: str, payload: dict, headers: dict[str, str], *, timeout: int = 6) -> tuple[int, dict]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(65536).decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read(1024).decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {' '.join(raw.split())[:200]}") from exc


def _hydrate_outbox_html(row: EmailOutbox) -> str | None:
    body = row.context_json.get("html_body", "")
    has_otp = "{{OTP_PLACEHOLDER}}" in body
    has_reset = "{{RESET_LINK_PLACEHOLDER}}" in body
    if not has_otp and not has_reset:
        return body
    if row.expires_at and timezone.now() > row.expires_at:
        return None
    secret = row.get_secret()
    if not secret:
        return None
    escaped = html.escape(secret)
    if has_otp:
        body = body.replace("{{OTP_PLACEHOLDER}}", escaped)
    if has_reset:
        body = body.replace("{{RESET_LINK_PLACEHOLDER}}", escaped)
    return body


def _send_via_brevo(row: EmailOutbox, subject: str, html_body: str) -> str | None:
    api_key = (getattr(settings, "BREVO_API_KEY", "") or "").strip()
    if not api_key:
        return None
    base_url = (getattr(settings, "BREVO_BASE_URL", "") or "https://api.brevo.com/v3").strip().rstrip("/")
    from_email = (getattr(settings, "BREVO_FROM_EMAIL", "") or "noreply@certischolar.company").strip()
    from_name = (getattr(settings, "BREVO_FROM_NAME", "") or "CertiScholar").strip()
    _, data = _post_provider_json(
        f"{base_url}/smtp/email",
        {
            "sender": {"name": from_name, "email": from_email},
            "to": [{"email": row.to_email}],
            "subject": subject,
            "htmlContent": html_body,
            "headers": {"X-CertiScholar-Outbox-ID": str(row.id)},
        },
        {"api-key": api_key},
    )
    msg_id = str(data.get("messageId") or "").strip()
    if not msg_id:
        raise RuntimeError("brevo missing messageId receipt")
    return msg_id


def _send_via_mailjet(row: EmailOutbox, subject: str, html_body: str) -> str | None:
    api_key = (getattr(settings, "MAILJET_API_KEY", "") or "").strip()
    secret_key = (getattr(settings, "MAILJET_SECRET_KEY", "") or "").strip()
    if not api_key or not secret_key:
        return None
    base_url = (getattr(settings, "MAILJET_BASE_URL", "") or "https://api.mailjet.com/v3.1").strip().rstrip("/")
    from_email = (getattr(settings, "MAILJET_FROM_EMAIL", "") or "noreply@certischolar.company").strip()
    from_name = (getattr(settings, "MAILJET_FROM_NAME", "") or "CertiScholar").strip()
    auth = base64.b64encode(f"{api_key}:{secret_key}".encode("utf-8")).decode("ascii")
    _, data = _post_provider_json(
        f"{base_url}/send",
        {
            "Messages": [
                {
                    "From": {"Email": from_email, "Name": from_name},
                    "To": [{"Email": row.to_email}],
                    "Subject": subject,
                    "HTMLPart": html_body,
                    "CustomID": str(row.id),
                }
            ]
        },
        {"Authorization": f"Basic {auth}"},
    )
    messages = data.get("Messages") or []
    if len(messages) != 1 or messages[0].get("Status") != "success":
        raise RuntimeError("mailjet rejected message")
    to_list = messages[0].get("To") or []
    msg_id = str(to_list[0].get("MessageID") or "").strip() if to_list else ""
    if not msg_id:
        raise RuntimeError("mailjet missing MessageID receipt")
    return msg_id


def _send_via_resend(row: EmailOutbox, subject: str, html_body: str) -> str | None:
    api_key = (getattr(settings, "RESEND_API_KEY", "") or "").strip()
    if not api_key:
        return None
    base_url = (getattr(settings, "RESEND_BASE_URL", "") or "https://api.resend.com").strip().rstrip("/")
    from_email = (getattr(settings, "RESEND_FROM_EMAIL", "") or "noreply@certischolar.company").strip()
    from_name = (getattr(settings, "RESEND_FROM_NAME", "") or "CertiScholar").strip()
    sender = f"{from_name} <{from_email}>" if from_name else from_email
    _, data = _post_provider_json(
        f"{base_url}/emails",
        {"from": sender, "to": [row.to_email], "subject": subject, "html": html_body},
        {"Authorization": f"Bearer {api_key}", "Idempotency-Key": str(row.id)},
    )
    msg_id = str(data.get("id") or "").strip()
    if not msg_id:
        raise RuntimeError("resend missing id receipt")
    return msg_id


def dispatch_direct_email(outbox_id) -> bool:
    """Fallback transactional waterfall directly from Core when Redis/Notify is unavailable."""
    with transaction.atomic():
        row = EmailOutbox.objects.select_for_update().filter(id=outbox_id).first()
        if not row or row.is_terminal():
            return False
        subject = (row.context_json.get("subject") or "").strip()
        html_body = _hydrate_outbox_html(row)
        if not subject or not html_body:
            return False

        last_error = ""
        for provider_name, sender in (
            ("brevo", _send_via_brevo),
            ("mailjet", _send_via_mailjet),
            ("resend", _send_via_resend),
        ):
            try:
                msg_id = sender(row, subject, html_body)
            except Exception as exc:
                last_error = f"{provider_name}: {exc}"
                logger.warning("Direct Core %s dispatch failed for outbox %s: %s", provider_name, outbox_id, exc)
                continue
            if not msg_id:
                continue
            now = timezone.now()
            row.status = EmailOutbox.STATUS_ACCEPTED
            row.provider_name = provider_name
            row.provider_message_id = msg_id
            row.failure_reason = ""
            row.attempt_count = row.attempt_count + 1
            row.accepted_at = now
            row.encrypted_secret = None
            row.save(
                update_fields=[
                    "status", "provider_name", "provider_message_id",
                    "failure_reason", "attempt_count", "accepted_at", "encrypted_secret", "updated_at",
                ]
            )
            return True

        if last_error:
            row.failure_reason = last_error[:1000]
            row.save(update_fields=["failure_reason", "updated_at"])
        return False


def _wake_notify_service() -> None:
    base_url = (getattr(settings, "NOTIFY_SERVICE_URL", "") or "").strip().rstrip("/")
    if not base_url:
        return
    try:
        req = urllib.request.Request(f"{base_url}/healthz", method="GET")
        with urllib.request.urlopen(req, timeout=4):
            pass
    except Exception as exc:
        logger.debug("Could not wake Notify service at %s: %s", base_url, exc)


def dispatch_outbox(outbox_id) -> bool:
    """Deliver critical emails directly if configured, otherwise publish to Notify stream + wake ping."""
    row = EmailOutbox.objects.filter(id=outbox_id).only("priority").first()
    if row and row.priority == EmailOutbox.PRIORITY_CRITICAL and getattr(settings, "NOTIFY_DIRECT_CRITICAL_EMAIL", False):
        if dispatch_direct_email(outbox_id):
            return True
    if publish_outbox_to_stream(outbox_id):
        _wake_notify_service()
        return True
    return dispatch_direct_email(outbox_id)


def queue_email_notification(
    *,
    to_email: str,
    template_name: str,
    recipient_name: str = "",
    scheme_title: str = "",
    app_number: str = "",
    portal_url: str = "",
    priority: str = EmailOutbox.PRIORITY_NORMAL,
    secret: str | None = None,
    ttl_minutes: int | None = None,
    tenant_id: str = "",
) -> EmailOutbox:
    revision = None
    if tenant_id and not secret and template_name in NAMES:
        revision = NotificationTemplate.objects.filter(
            institution_id=tenant_id, status=NotificationTemplate.Status.PUBLISHED, name=template_name,
        ).first()
    if revision:
        subject, html_body = render_custom(revision, {
            "recipient_name": recipient_name, "scheme_title": scheme_title,
            "application_number": app_number, "portal_url": portal_url,
        })
    else:
        subject, html_body = render_template(template_name, recipient_name, scheme_title, app_number, portal_url)
    row = EmailOutbox(
        to_email=(to_email or "").strip().lower(),
        template_name=template_name,
        tenant_id=tenant_id,
        template_revision=revision,
        priority=priority,
        context_json={"subject": subject, "html_body": html_body},
        expires_at=timezone.now() + timedelta(minutes=ttl_minutes) if ttl_minutes else None,
    )
    if secret:
        row.set_secret(secret)
    row.save()

    transaction.on_commit(lambda oid=row.id: dispatch_outbox(oid))
    return row


def replay_pending_outbox(*, batch_size: int = 50, stale_minutes: int = 2) -> dict[str, int]:
    """Expire stale secret rows and republish pending/stuck outbox rows to Redis Streams."""
    now = timezone.now()
    stale_cutoff = now - timedelta(minutes=max(1, stale_minutes))

    expired_qs = EmailOutbox.objects.filter(
        status__in=[
            EmailOutbox.STATUS_PENDING,
            EmailOutbox.STATUS_PUBLISHED,
            EmailOutbox.STATUS_IN_FLIGHT,
            EmailOutbox.STATUS_RETRYING,
        ],
        expires_at__isnull=False,
        expires_at__lte=now,
    )
    expired_count = 0
    for row_id in expired_qs.values_list("id", flat=True)[:batch_size]:
        expired_count += expired_qs.filter(id=row_id).update(
            status=EmailOutbox.STATUS_FAILED,
            failure_reason="Secret expired before stream dispatch.",
            encrypted_secret=None,
            updated_at=now,
        )

    candidates = EmailOutbox.objects.filter(
        Q(status=EmailOutbox.STATUS_PENDING)
        | Q(
            status__in=[EmailOutbox.STATUS_PUBLISHED, EmailOutbox.STATUS_IN_FLIGHT],
            last_published_at__lt=stale_cutoff,
        )
        | Q(
            status__in=[EmailOutbox.STATUS_PUBLISHED, EmailOutbox.STATUS_IN_FLIGHT],
            last_published_at__isnull=True,
            created_at__lt=stale_cutoff,
        )
    ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now)).order_by("created_at")[:batch_size]

    checked = 0
    republished = 0
    for row in candidates:
        checked += 1
        if publish_outbox_to_stream(row.id):
            republished += 1
        elif dispatch_direct_email(row.id):
            republished += 1

    return {"checked": checked, "republished": republished, "expired": expired_count}
