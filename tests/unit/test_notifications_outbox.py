import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.identity.models import User
from apps.notifications.models import EmailOutbox, ProviderDeliveryReceipt
from apps.notifications.publisher import queue_email_notification


ENGINE_HEADERS = {"HTTP_X_INTERNAL_ENGINE_SECRET": "engine-secret-test"}


@pytest.mark.django_db
@override_settings(INTERNAL_ENGINE_SECRET="engine-secret-test")
def test_outbox_secret_hydration_scrub_and_state_machine(client):
    row = queue_email_notification(
        to_email="scholar@lpu.in",
        template_name="password_reset",
        recipient_name="Asha",
        priority=EmailOutbox.PRIORITY_CRITICAL,
        secret="739201",
        ttl_minutes=10,
    )
    assert row.encrypted_secret and "739201" not in row.encrypted_secret
    assert "{{OTP_PLACEHOLDER}}" in row.context_json["html_body"]

    # Unauthorized call rejected
    assert client.get(f"/internal/v1/notify/secret/{row.id}/").status_code == 401

    # Engine hydrates ephemeral secret
    sec_res = client.get(f"/internal/v1/notify/secret/{row.id}/", **ENGINE_HEADERS)
    assert sec_res.status_code == 200
    assert sec_res.json()["secret"] == "739201"

    # Recover endpoint works while non-terminal
    rec_res = client.get(f"/internal/v1/notify/recover/{row.id}/", **ENGINE_HEADERS)
    assert rec_res.status_code == 200
    assert rec_res.json()["to"] == "scholar@lpu.in"

    # Transition to accepted immediately scrubs encrypted_secret to NULL
    acc_res = client.post(
        f"/internal/v1/notify/job/{row.id}/status/",
        data=json.dumps({"status": "accepted", "provider": "brevo", "provider_message_id": "<msg-123>"}),
        content_type="application/json",
        **ENGINE_HEADERS,
    )
    assert acc_res.status_code == 200
    row.refresh_from_db()
    assert row.status == EmailOutbox.STATUS_ACCEPTED
    assert row.encrypted_secret is None

    # Terminal state rejects downgrade to retrying
    client.post(
        f"/internal/v1/notify/job/{row.id}/status/",
        data=json.dumps({"status": "retrying", "reason": "should-ignore"}),
        content_type="application/json",
        **ENGINE_HEADERS,
    )
    row.refresh_from_db()
    assert row.status == EmailOutbox.STATUS_ACCEPTED


@pytest.mark.django_db
@override_settings(INTERNAL_ENGINE_SECRET="engine-secret-test")
def test_expired_secret_rejected(client):
    row = queue_email_notification(
        to_email="expired@lpu.in",
        template_name="password_reset",
        secret="111222",
        ttl_minutes=5,
    )
    EmailOutbox.objects.filter(id=row.id).update(expires_at=timezone.now() - timedelta(minutes=1))
    res = client.get(f"/internal/v1/notify/secret/{row.id}/", **ENGINE_HEADERS)
    assert res.status_code == 410


@pytest.mark.django_db
@override_settings(RESEND_WEBHOOK_SECRET="whsec_" + base64.b64encode(b"supersecretkey123").decode("ascii"))
def test_resend_svix_webhook_marks_outbox_bounced(client):
    row = EmailOutbox.objects.create(
        to_email="bounce@lpu.in",
        template_name="application_submitted",
        status=EmailOutbox.STATUS_ACCEPTED,
        provider_name="resend",
        provider_message_id="re_msg_99",
    )
    body = json.dumps({"type": "email.bounced", "data": {"email_id": "re_msg_99"}}).encode("utf-8")
    svix_id = "msg_1"
    svix_ts = str(int(time.time()))
    sig = base64.b64encode(
        hmac.new(b"supersecretkey123", f"{svix_id}.{svix_ts}.".encode("utf-8") + body, hashlib.sha256).digest()
    ).decode("ascii")

    res = client.post(
        "/api/v1/webhooks/notify/resend/",
        data=body,
        content_type="application/json",
        HTTP_SVIX_ID=svix_id,
        HTTP_SVIX_TIMESTAMP=svix_ts,
        HTTP_SVIX_SIGNATURE=f"v1,{sig}",
    )
    assert res.status_code == 200
    row.refresh_from_db()
    assert row.status == EmailOutbox.STATUS_BOUNCED


@pytest.mark.django_db
@override_settings(BREVO_WEBHOOK_SECRET="brevo-bearer-secret")
def test_brevo_webhook_accepts_bearer_and_header(client):
    row = EmailOutbox.objects.create(
        to_email="brevo-bounce@lpu.in",
        template_name="application_submitted",
        status=EmailOutbox.STATUS_ACCEPTED,
        provider_name="brevo",
        provider_message_id="<brevo-msg-99>",
    )
    payload = json.dumps({"event": "hard_bounce", "message-id": "<brevo-msg-99>"})
    res = client.post(
        "/api/v1/webhooks/notify/brevo/",
        data=payload,
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer brevo-bearer-secret",
    )
    assert res.status_code == 200
    row.refresh_from_db()
    assert row.status == EmailOutbox.STATUS_BOUNCED


@pytest.mark.django_db
@override_settings(INTERNAL_ENGINE_SECRET="engine-secret-test", BREVO_WEBHOOK_SECRET="webhook-secret-test")
def test_delivery_receipt_received_before_acceptance_survives_and_deduplicates(client):
    row = EmailOutbox.objects.create(to_email="recipient@example.test", template_name="application_submitted")
    path = "/api/v1/webhooks/notify/brevo/"
    payload = {"message-id": "local-receipt", "event": "delivered"}
    headers = {"HTTP_X_WEBHOOK_SECRET": "webhook-secret-test"}
    assert client.post(path, payload, content_type="application/json", **headers).json()["duplicate"] is False
    assert client.post(path, payload, content_type="application/json", **headers).json()["duplicate"] is True
    assert ProviderDeliveryReceipt.objects.filter(applied_at__isnull=True).count() == 1

    status = client.post(
        f"/internal/v1/notify/job/{row.id}/status/",
        {"status": "accepted", "provider": "brevo", "provider_message_id": "local-receipt"},
        content_type="application/json", **ENGINE_HEADERS,
    )
    assert status.json()["status"] == EmailOutbox.STATUS_DELIVERED
    assert ProviderDeliveryReceipt.objects.filter(applied_at__isnull=False).count() == 1


@pytest.mark.django_db
def test_notifications_admin_renders(client):
    admin_user = User.objects.create_superuser(
        email="notify-admin@lpu.in", full_name="Notify Admin", password="AdminPassword!2026"
    )
    EmailOutbox.objects.create(
        to_email="scholar@lpu.in",
        template_name="scholar_passport_issued",
        status=EmailOutbox.STATUS_ACCEPTED,
    )
    client.force_login(admin_user)
    assert client.get("/admin/notifications/emailoutbox/").status_code == 200


@pytest.mark.django_db
@override_settings(INTERNAL_ENGINE_SECRET="engine-secret-test")
def test_outbox_replay_expires_overdue_and_republishes_pending(client, monkeypatch):
    overdue = queue_email_notification(
        to_email="old@lpu.in",
        template_name="password_reset",
        secret="998877",
        ttl_minutes=5,
    )
    EmailOutbox.objects.filter(id=overdue.id).update(expires_at=timezone.now() - timedelta(minutes=2))

    pending = queue_email_notification(
        to_email="pending@lpu.in",
        template_name="application_submitted",
        scheme_title="LPU Merit",
    )

    republished_ids = []

    def fake_publish(outbox_id):
        republished_ids.append(str(outbox_id))
        return True

    monkeypatch.setattr("apps.notifications.publisher.publish_outbox_to_stream", fake_publish)

    res = client.post(
        "/internal/v1/notify/outbox/replay/",
        data=json.dumps({}),
        content_type="application/json",
        **ENGINE_HEADERS,
    )
    assert res.status_code == 200
    data = res.json()
    assert data["expired"] == 1
    assert data["republished"] == 1
    assert str(pending.id) in republished_ids
    overdue.refresh_from_db()
    assert overdue.status == EmailOutbox.STATUS_FAILED
    assert overdue.encrypted_secret is None


@pytest.mark.django_db
@override_settings(
    BREVO_API_KEY="brevo-test-key",
    RESEND_API_KEY="resend-test-key",
    RESEND_FROM_EMAIL="noreply@certischolar.company",
    NOTIFY_DIRECT_CRITICAL_EMAIL=True,
)
def test_direct_core_waterfall_hydrates_otp_and_falls_back_on_brevo_error(monkeypatch):
    from apps.notifications.publisher import dispatch_outbox

    sent_calls = []

    def fake_post(url, payload, headers, *, timeout=6):
        sent_calls.append((url, payload, headers))
        if "brevo" in url:
            raise RuntimeError("HTTP 400: sender not verified")
        return 200, {"id": "re_direct_123"}

    monkeypatch.setattr("apps.notifications.publisher._post_provider_json", fake_post)

    row = queue_email_notification(
        to_email="student@lpu.in",
        template_name="password_reset",
        recipient_name="Asha",
        priority=EmailOutbox.PRIORITY_CRITICAL,
        secret="654321",
        ttl_minutes=10,
    )
    assert dispatch_outbox(row.id) is True

    row.refresh_from_db()
    assert row.status == EmailOutbox.STATUS_ACCEPTED
    assert row.provider_name == "resend"
    assert row.provider_message_id == "re_direct_123"
    assert row.encrypted_secret is None
    assert len(sent_calls) == 2
    assert "654321" in sent_calls[1][1]["html"]
    assert "{{OTP_PLACEHOLDER}}" not in sent_calls[1][1]["html"]
