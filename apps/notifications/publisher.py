"""Transactional email template rendering and Redis Stream outbox publisher."""
import html
import logging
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

    if template_name in {"staff_invited", "reviewer_assigned", "committee_assigned"}:
        title, lead = {
            "staff_invited": ("Institutional staff invitation", f"{scheme} has invited you to a staff role."),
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

    transaction.on_commit(lambda oid=row.id: publish_outbox_to_stream(oid))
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

    return {"checked": checked, "republished": republished, "expired": expired_count}
