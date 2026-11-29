import json

import pytest
from django.test import override_settings

from apps.identity.models import AuthAuditEvent, AuthProvider, Role, User


INTERNAL_HEADERS = {"HTTP_X_INTERNAL_SECRET": "test-gateway-secret"}


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret")
def test_health_and_ready_endpoints(client):
    assert client.get("/healthz").status_code == 200
    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["ready"] is True


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret")
def test_internal_secret_required(client):
    res = client.post(
        "/internal/v1/auth/verify",
        data=json.dumps({"identifier": "a@b.com", "password": "password123"}),
        content_type="application/json",
    )
    assert res.status_code == 403


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret")
def test_register_prevents_role_escalation_and_verifies_by_email_or_reg_id(client):
    reg_res = client.post(
        "/internal/v1/auth/register",
        data=json.dumps(
            {
                "email": "Asha.Sharma@lpu.co.in",
                "name": "Asha Sharma",
                "reg_id": "12319901",
                "password": "StrongPassword!2026",
                "role": "admin",
            }
        ),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert reg_res.status_code == 201
    user_data = reg_res.json()["user"]
    assert user_data["primary_role"] == Role.STUDENT
    assert user_data["reg_id"] == "12319901"

    login_by_reg = client.post(
        "/internal/v1/auth/verify",
        data=json.dumps({"identifier": "12319901", "password": "StrongPassword!2026"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert login_by_reg.status_code == 200
    assert login_by_reg.json()["user"]["email"] == "asha.sharma@lpu.co.in"

    bad_login = client.post(
        "/internal/v1/auth/verify",
        data=json.dumps({"identifier": "asha.sharma@lpu.co.in", "password": "wrong-password"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert bad_login.status_code == 401
    assert AuthAuditEvent.objects.filter(event_type="LOGIN_FAILED", outcome="failed").count() == 1
    assert AuthAuditEvent.objects.filter(event_type="LOGIN_SUCCESS", outcome="success").count() == 1


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret")
def test_oidc_sync_preserves_django_admin_role_assignment(client):
    user = User.objects.create_user(
        email="dean@lpu.co.in",
        full_name="Dean Singh",
        role=Role.COMMITTEE,
        auth_provider=AuthProvider.PASSWORD,
        password="InitialPassword123",
    )

    sync = client.post(
        "/internal/v1/auth/oidc-sync",
        data=json.dumps(
            {
                "sub": "google-oauth2|998877",
                "iss": "https://dev-vqhtmrytsmj51pfp.us.auth0.com/",
                "email": "dean@lpu.co.in",
                "name": "Dean Singh",
                "given_name": "Dean",
                "family_name": "Singh",
                "nickname": "dean",
                "picture": "https://example.com/dean.png",
                "acr": "cs-loa2",
                "groups": ["cs-committee"],
                "auth_time": 1764430000,
                "primary_role": "student",
            }
        ),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert sync.status_code == 200
    synced = sync.json()["user"]
    assert synced["primary_role"] == Role.COMMITTEE
    user.refresh_from_db()
    assert user.auth_provider == AuthProvider.HYBRID
    assert user.oidc_subject == "google-oauth2|998877"
    assert user.given_name == "Dean"
    assert user.picture_url == "https://example.com/dean.png"
    assert user.oidc_groups == ["cs-committee"]
    assert user.last_oidc_acr == "cs-loa2"
    assert user.login_count == 1


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret")
def test_password_reset_flow_and_attempt_lockout(client):
    User.objects.create_user(
        email="reset@lpu.co.in",
        full_name="Reset User",
        password="OldPassword123",
    )

    req = client.post(
        "/internal/v1/auth/password-reset/request",
        data=json.dumps({"email": "reset@lpu.co.in"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert req.status_code == 200
    code = req.json()["code"]
    assert len(code) == 6

    bad = client.post(
        "/internal/v1/auth/password-reset/confirm",
        data=json.dumps(
            {"email": "reset@lpu.co.in", "code": "000000", "new_password": "NewPassword123"}
        ),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert bad.status_code == 400

    good = client.post(
        "/internal/v1/auth/password-reset/confirm",
        data=json.dumps(
            {"email": "reset@lpu.co.in", "code": code, "new_password": "NewPassword123"}
        ),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert good.status_code == 200

    verify = client.post(
        "/internal/v1/auth/verify",
        data=json.dumps({"identifier": "reset@lpu.co.in", "password": "NewPassword123"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert verify.status_code == 200


@pytest.mark.django_db
def test_django_admin_renders_users_and_audit_log(client):
    admin_user = User.objects.create_superuser(
        email="registrar@lpu.co.in",
        full_name="University Registrar",
        password="AdminPassword!2026",
    )
    AuthAuditEvent.objects.create(
        event_type="LOGIN_SUCCESS",
        outcome="success",
        user=admin_user,
        email_attempted=admin_user.email,
        role=admin_user.role,
        provider=AuthProvider.PASSWORD,
    )
    client.force_login(admin_user)
    assert client.get("/admin/identity/user/").status_code == 200
    assert client.get("/admin/identity/authauditevent/").status_code == 200
    assert client.get(f"/admin/identity/user/{admin_user.id}/change/").status_code == 200


@pytest.mark.django_db
def test_ensure_superuser_is_idempotent(monkeypatch):
    from django.core.management import call_command

    monkeypatch.setenv("DJANGO_SUPERUSER_EMAIL", "admin@certischolar.company")
    monkeypatch.setenv("DJANGO_SUPERUSER_PASSWORD", "BootstrapAdmin!2026")
    monkeypatch.setenv("DJANGO_SUPERUSER_FULL_NAME", "Platform Admin")

    call_command("ensure_superuser")
    call_command("ensure_superuser")

    admin = User.objects.get(email="admin@certischolar.company")
    assert admin.is_superuser and admin.is_staff and admin.role == Role.ADMIN
