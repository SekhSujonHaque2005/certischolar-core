import json
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import AuthAuditEvent, AuthProvider, EnrollmentConsent, Role, User
from apps.notifications.models import EmailOutbox


INTERNAL_HEADERS = {"HTTP_X_INTERNAL_SECRET": "test-gateway-secret"}


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret")
def test_health_and_ready_endpoints(client):
    root = client.get("/", follow=True)
    assert root.redirect_chain == [("/healthz", 302)]
    assert root.json()["service"] == "certischolar-core"
    assert client.get("/healthz").status_code == 200
    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["ready"] is True


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret")
def test_identity_rejects_invalid_json_and_text(client):
    route = "/internal/v1/auth/verify"
    for data in (
        json.dumps({"identifier": "invalid\ud800@example.test", "password": "unused"}),
        '{"number": ' + "1" * 5000 + '}',
    ):
        response = client.post(route, data, content_type="application/json", **INTERNAL_HEADERS)
        assert response.status_code == 400
        assert response.json()["code"] == "bad_request"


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
    data = {
        "email": "Asha.Sharma@lpu.co.in", "name": "Asha Sharma", "reg_id": "12319901",
        "password": "StrongPassword!2026", "role": "admin",
    }
    rejected = client.post("/internal/v1/auth/register", data=data, content_type="application/json", **INTERNAL_HEADERS)
    assert rejected.status_code == 400
    assert not User.objects.filter(reg_id="12319901").exists()
    reg_res = client.post(
        "/internal/v1/auth/register",
        data={**data, "dpdp_consent": True},
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert reg_res.status_code == 201
    user_data = reg_res.json()["user"]
    assert user_data["primary_role"] == Role.STUDENT
    assert user_data["reg_id"] == "12319901"
    assert EnrollmentConsent.objects.get(user_id=user_data["user_id"]).request_id == reg_res.headers["X-Request-ID"]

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
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret", AUTH_JWT_SECRET="test-portal-secret", OIDC_REQUIRED_ACR="cs-loa2")
def test_oidc_sync_requires_explicit_linking_and_preserves_role(client):
    user = User.objects.create_user(
        email="dean@lpu.co.in",
        full_name="Dean Singh",
        role=Role.COMMITTEE,
        auth_provider=AuthProvider.PASSWORD,
        password="InitialPassword123",
    )

    # Unlinked existing email must be rejected instead of silently merging accounts.
    unlinked = client.post(
        "/internal/v1/auth/oidc-sync",
        data=json.dumps(
            {
                "sub": "google-oauth2|998877",
                "iss": "https://dev-vqhtmrytsmj51pfp.us.auth0.com/",
                "email": "dean@lpu.co.in",
                "acr": "cs-loa2",
                "groups": ["cs-committee"],
                "primary_role": "student",
            }
        ),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert unlinked.status_code == 409
    assert unlinked.json()["link_required"] is True

    approver = User.objects.create_user(email="approver@example.test", full_name="Test administrator", role=Role.ADMIN)
    approval = encode_hs256_jwt(approver, "test-portal-secret", acr="cs-loa2")
    link_data = json.dumps({
        "sub": "google-oauth2|998877",
        "iss": "https://dev-vqhtmrytsmj51pfp.us.auth0.com/",
        "email": "dean@lpu.co.in",
        "admin_verified": True,
    })
    assert client.post(
        "/internal/v1/auth/oidc-link", data=link_data, content_type="application/json", **INTERNAL_HEADERS,
    ).status_code == 403
    linked = client.post(
        "/internal/v1/auth/oidc-link", data=link_data, content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {approval}", **INTERNAL_HEADERS,
    )
    assert linked.status_code == 200

    # Subsequent OIDC login matches (iss, sub) strictly and preserves COMMITTEE role.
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
    assert user.oidc_issuer == "https://dev-vqhtmrytsmj51pfp.us.auth0.com/"
    assert user.oidc_subject == "google-oauth2|998877"
    assert user.given_name == "Dean"
    assert user.picture_url == "https://example.com/dean.png"
    assert user.oidc_groups == ["cs-committee"]
    assert user.last_oidc_acr == "cs-loa2"
    assert user.login_count == 1


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret", AUTH_JWT_SECRET="portal-jwt-test-secret")
def test_password_reset_flow_and_attempt_lockout(client):
    user = User.objects.create_user(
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
    body = req.json()
    assert body["issued"] is True
    assert "code" not in body
    outbox = EmailOutbox.objects.get(id=body["outbox_id"])
    code = outbox.get_secret()
    assert len(code) == 6

    repeated = client.post(
        "/internal/v1/auth/password-reset/request",
        data=json.dumps({"email": user.email}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert repeated.json()["issued"] is False
    bad = client.post(
        "/internal/v1/auth/password-reset/confirm",
        data=json.dumps(
            {"email": "reset@lpu.co.in", "code": "000000" if code != "000000" else "000001", "new_password": "NewPassword123"}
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

    def portal_status(account):
        token = encode_hs256_jwt(account, "portal-jwt-test-secret")
        return client.get("/api/v1/auth/session/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code

    assert portal_status(user) == 401
    user.refresh_from_db()
    assert portal_status(user) == 200

    verify = client.post(
        "/internal/v1/auth/verify",
        data=json.dumps({"identifier": "reset@lpu.co.in", "password": "NewPassword123"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert verify.status_code == 200


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret")
def test_password_lockout_counts_email_and_registration_number_together(client):
    user = User.objects.create_user(
        email="lockout@example.test", full_name="Password Test", reg_id="10040009", password="KnownPassword123"
    )

    def verify(identifier, password):
        return client.post(
            "/internal/v1/auth/verify",
            data=json.dumps({"identifier": identifier, "password": password}),
            content_type="application/json",
            **INTERNAL_HEADERS,
        )

    for identifier in (user.email, user.reg_id, user.email, user.reg_id, user.email):
        assert verify(identifier, "InvalidPassword123").status_code == 401
    locked = verify(user.reg_id, "KnownPassword123")
    assert locked.status_code == 429
    assert 0 < int(locked.headers["Retry-After"]) <= 900

    User.objects.filter(pk=user.pk).update(password_locked_until=timezone.now() - timedelta(seconds=1))
    assert verify(user.email, "KnownPassword123").status_code == 200
    user.refresh_from_db()
    assert user.password_failed_attempts == 0
    assert user.password_locked_until is None


@pytest.mark.django_db
@override_settings(
    CORE_INTERNAL_SECRET="test-gateway-secret",
    AUTH_JWT_SECRET="portal-jwt-test-secret",
    OIDC_REQUIRED_ACR="cs-loa2",
)
def test_staff_mfa_enforced_and_gateway_session_revocation(client):
    reviewer = User.objects.create_user(
        email="rev@lpu.co.in",
        full_name="Reviewer One",
        role=Role.REVIEWER,
        password="StaffPassword123",
    )
    client.force_login(reviewer)
    assert client.get("/api/v1/reviewer/cases/").status_code == 401
    client.logout()

    # Privileged staff cannot sign in with password or trigger password recovery.
    pw_attempt = client.post(
        "/internal/v1/auth/verify",
        data=json.dumps({"identifier": "rev@lpu.co.in", "password": "StaffPassword123"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert pw_attempt.status_code == 403

    reset_attempt = client.post(
        "/internal/v1/auth/password-reset/request",
        data=json.dumps({"identifier": "rev@lpu.co.in"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert reset_attempt.status_code == 200
    assert reset_attempt.json()["issued"] is False

    # Bearer JWT without required staff ACR is rejected on reviewer portal routes.
    weak_jwt = encode_hs256_jwt(reviewer, "portal-jwt-test-secret", sid="sid-weak")
    assert (
        client.get(
            "/api/v1/reviewer/cases/",
            HTTP_AUTHORIZATION=f"Bearer {weak_jwt}",
        ).status_code
        == 401
    )

    # Bearer JWT with matching ACR succeeds until gateway logout revokes its sid.
    strong_jwt = encode_hs256_jwt(reviewer, "portal-jwt-test-secret", sid="sid-strong", acr="cs-loa2")
    assert (
        client.get(
            "/api/v1/reviewer/cases/",
            HTTP_AUTHORIZATION=f"Bearer {strong_jwt}",
        ).status_code
        == 200
    )

    logout_res = client.post(
        "/internal/v1/auth/logout",
        data=json.dumps({"sid": "sid-strong", "user_id": str(reviewer.id), "email": reviewer.email}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert logout_res.status_code == 200

    assert (
        client.get(
            "/api/v1/reviewer/cases/",
            HTTP_AUTHORIZATION=f"Bearer {strong_jwt}",
        ).status_code
        == 401
    )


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


@pytest.mark.django_db
@override_settings(
    CORE_INTERNAL_SECRET="test-gateway-secret",
    AUTH_JWT_SECRET="portal-jwt-test-secret",
    OIDC_REQUIRED_ACR="cs-loa2",
    OIDC_ISSUER="https://dev-vqhtmrytsmj51pfp.us.auth0.com/",
)
def test_pilot_seed_staff_password_login_and_oidc_autolink(client):
    pilot_reviewer = User.objects.create_user(
        email="reviewer.pilot@certischolar.company",
        full_name="Verification Officer (Pilot)",
        role=Role.REVIEWER,
        tenant_id="lpu-main",
        is_staff=True,
        email_verified=True,
        password="PilotSeedPassword123",
    )

    pw_login = client.post(
        "/internal/v1/auth/verify",
        data=json.dumps({"identifier": "reviewer.pilot@certischolar.company", "password": "PilotSeedPassword123"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert pw_login.status_code == 200
    assert pw_login.json()["user"]["primary_role"] == Role.REVIEWER

    portal_jwt = encode_hs256_jwt(pilot_reviewer, "portal-jwt-test-secret", sid="sid-pilot")
    assert (
        client.get("/api/v1/reviewer/cases/", HTTP_AUTHORIZATION=f"Bearer {portal_jwt}").status_code
        == 200
    )

    # First OIDC sign-in for an unlinked pilot seed account links automatically when verified.
    oidc_sync = client.post(
        "/internal/v1/auth/oidc-sync",
        data=json.dumps(
            {
                "sub": "auth0|pilot-rev-1",
                "iss": "https://dev-vqhtmrytsmj51pfp.us.auth0.com/",
                "email": "reviewer.pilot@certischolar.company",
                "acr": "cs-loa2",
                "groups": ["cs-student"],
                "primary_role": "student",
                "tenant_id": "lpu-main",
            }
        ),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert oidc_sync.status_code == 200
    assert oidc_sync.json()["user"]["primary_role"] == Role.REVIEWER
    pilot_reviewer.refresh_from_db()
    assert pilot_reviewer.auth_provider == AuthProvider.HYBRID
    assert pilot_reviewer.oidc_subject == "auth0|pilot-rev-1"


@pytest.mark.django_db
@override_settings(CORE_INTERNAL_SECRET="test-gateway-secret", AUTH_JWT_SECRET="portal-jwt-test-secret")
def test_password_reset_by_reg_id_works_before_admin_verification_and_from_onboarding(client):
    from apps.identity.models import OnboardingVerification

    # Case 1: Student has regId only in unverified OnboardingVerification (SSO user before admin approval)
    sso_student = User.objects.create_user(
        email="sso-unverified@lpu.in",
        full_name="SSO Student",
        role=Role.STUDENT,
        password=None,
    )
    OnboardingVerification.objects.create(
        user=sso_student,
        status=OnboardingVerification.Status.UNDER_REVIEW,
        kyc_status=OnboardingVerification.KycStatus.IN_REVIEW,
        declared_data={"fullName": "SSO Student", "regId": "12309988"},
        ocr_summary={"aiVerification": {"extractedFields": {"registrationId": "12309988"}}},
    )

    req = client.post(
        "/internal/v1/auth/password-reset/request",
        data=json.dumps({"identifier": "12309988"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert req.status_code == 200
    assert req.json()["issued"] is True
    outbox = EmailOutbox.objects.get(id=req.json()["outbox_id"])
    assert outbox.to_email == "sso-unverified@lpu.in"
    code = outbox.get_secret()

    confirm = client.post(
        "/internal/v1/auth/password-reset/confirm",
        data=json.dumps({"identifier": "12309988", "code": code, "new_password": "NewStudentPass123"}),
        content_type="application/json",
        **INTERNAL_HEADERS,
    )
    assert confirm.status_code == 200
    assert confirm.json()["reset"] is True

    # Case 2: Updating Profile regId works before admin verification
    sso_student.refresh_from_db()
    token = encode_hs256_jwt(sso_student, "portal-jwt-test-secret")
    patch = client.patch(
        "/api/v1/account/profile/",
        data=json.dumps({"fullName": "SSO Student", "regId": "12309989"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert patch.status_code == 200
    sso_student.refresh_from_db()
    assert sso_student.reg_id == "12309989"
