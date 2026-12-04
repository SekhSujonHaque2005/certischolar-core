"""Internal gateway API endpoints bridging certischolar-auth to Django DB and Admin."""
import hashlib
import hmac
import ipaddress
import json
import secrets
from datetime import datetime, timedelta, timezone as dt_timezone
from functools import lru_cache, wraps

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.http import JsonResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.documents.scanning import malware_scan_configured
from apps.documents.storage import private_storage_configured
from apps.institutions.models import Institution, InstitutionEvent, StaffInvitation
from apps.notifications.models import EmailOutbox
from apps.notifications.publisher import queue_email_notification
from certischolar.api import is_database_text, uuid_value

from .authentication import is_pilot_seed_account, is_privileged_user, resolve_portal_user
from .models import (
    AuthAuditEvent, AuthProvider, EnrollmentConsent, OnboardingVerification,
    PasswordResetToken, RevokedGatewaySession, Role, User, UserProfile,
)

RESET_TTL_MINUTES = 10
MAX_RESET_ATTEMPTS = 5
MAX_PASSWORD_FAILURES = 5
PASSWORD_LOCK_DURATION = timedelta(minutes=15)
RESET_REQUEST_COOLDOWN = timedelta(minutes=1)
IDENTITY_TEXT_FIELDS = {
    "identifier": 254, "email": 254, "reg_id": 32, "name": 160, "password": 1024, "new_password": 1024,
    "given_name": 80, "family_name": 80, "nickname": 80, "picture": 500, "iss": 255, "sub": 255,
    "role": 24, "primary_role": 24, "tenant_id": 64, "acr": 120, "sid": 128, "user_id": 36,
    "client_ip": 64, "user_agent": 1024, "event_type": 64, "outcome": 16, "provider": 32, "detail": 500, "code": 16,
}
SELF_SIGNUP_ROLES = {Role.STUDENT, Role.AGENCY}


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def _find_user_by_identifier(identifier: str, *, for_update: bool = False, active_only: bool = True) -> User | None:
    ident = (identifier or "").strip()
    if not ident:
        return None
    qs = User.objects.select_for_update() if for_update else User.objects
    if active_only:
        qs = qs.filter(is_active=True)
    user = qs.filter(Q(email=ident.lower()) | Q(reg_id=ident.upper())).first()
    if user is not None or "@" in ident:
        return user

    target = ident.upper()
    matched_ids = []
    onboarding_rows = OnboardingVerification.objects.filter(
        user__is_active=True, user__reg_id__isnull=True
    ).values_list("user_id", "declared_data", "ocr_summary")
    for uid, declared, ocr_summary in onboarding_rows:
        declared = declared if isinstance(declared, dict) else {}
        ocr = ocr_summary if isinstance(ocr_summary, dict) else {}
        extracted = (ocr.get("aiVerification") or {}).get("extractedFields") or {}
        candidates = (
            declared.get("regId"),
            declared.get("registrationId"),
            extracted.get("regId"),
            extracted.get("registrationId"),
        )
        if any(isinstance(val, str) and val.strip().upper() == target for val in candidates):
            matched_ids.append(uid)
            if len(matched_ids) > 1:
                return None
    if len(matched_ids) != 1:
        return None
    fallback_qs = User.objects.select_for_update() if for_update else User.objects
    return fallback_qs.filter(pk=matched_ids[0], is_active=True).first()


def _audit(
    event_type: str,
    outcome: str,
    *,
    user: User | None = None,
    email_attempted: str = "",
    role: str = "",
    provider: str = "",
    ip_address: str | None = None,
    user_agent: str = "",
    detail: str = "",
) -> None:
    AuthAuditEvent.objects.create(
        event_type=event_type,
        outcome=outcome,
        user=user,
        email_attempted=(email_attempted or (user.email if user else ""))[:254],
        role=(role or (user.role if user else ""))[:24],
        provider=provider[:24],
        ip_address=ip_address or None,
        user_agent=(user_agent or "")[:300],
        detail=detail[:500],
    )


def _json_body(request) -> tuple[dict | None, JsonResponse | None]:
    if request.content_type != "application/json":
        return None, JsonResponse({"error": "Content-Type must be application/json."}, status=415)
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, RecursionError):
        return None, JsonResponse({"error": "Invalid JSON payload."}, status=400)
    if not isinstance(data, dict):
        return None, JsonResponse({"error": "JSON object required."}, status=400)
    for name, limit in IDENTITY_TEXT_FIELDS.items():
        if name in data and (not isinstance(data[name], str) or len(data[name]) > limit or not is_database_text(data[name])):
            return None, JsonResponse({"error": f"Invalid {name}."}, status=400)
    for name in ("dpdp_consent", "admin_verified", "revoke_all"):
        if name in data and type(data[name]) is not bool:
            return None, JsonResponse({"error": f"{name} must be a boolean."}, status=400)
    for name, limit in (("auth_time", 4_102_444_800), ("ttl_seconds", 86_400)):
        if name in data and (type(data[name]) is not int or not 0 <= data[name] <= limit):
            return None, JsonResponse({"error": f"Invalid {name}."}, status=400)
    groups = data.get("groups")
    if groups is not None and (
        not isinstance(groups, list) or len(groups) > 100
        or any(not isinstance(group, str) or len(group) > 255 or not is_database_text(group) for group in groups)
    ):
        return None, JsonResponse({"error": "Invalid groups."}, status=400)
    return data, None


def _client_meta(payload: dict, request) -> tuple[str | None, str]:
    ip = (payload.get("client_ip") or "").strip() or None
    if not ip:
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        ip = (forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")) or None
    ua = (payload.get("user_agent") or request.META.get("HTTP_USER_AGENT") or "").strip()
    try:
        ip = str(ipaddress.ip_address(ip)) if ip else None
    except ValueError:
        ip = None
    return ip, ua


def require_internal_secret(view_fn):
    @wraps(view_fn)
    def wrapped(request, *args, **kwargs):
        expected = settings.CORE_INTERNAL_SECRET
        if not expected:
            return JsonResponse({"error": "Gateway secret is not configured."}, status=503)
        provided = request.headers.get("X-Internal-Secret", "")
        if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            return JsonResponse({"error": "Forbidden."}, status=403)
        return view_fn(request, *args, **kwargs)

    return wrapped


@require_GET
def service_root(request):
    return redirect("healthz")


@require_GET
def healthz(request):
    return JsonResponse(
        {
            "status": "UP",
            "service": "certischolar-core",
            "timestamp": timezone.now().isoformat(),
        }
    )


@lru_cache(maxsize=1)
def required_migrations():
    return frozenset(MigrationLoader(None).graph.leaf_nodes())


@require_GET
def readyz(request):
    if not (settings.DEBUG or settings.TESTING) and (
        not private_storage_configured(settings.DOCUMENT_STORAGE) or not malware_scan_configured()
    ):
        return JsonResponse({"ready": False}, status=503)
    try:
        applied = MigrationRecorder(connection).applied_migrations()
        if not required_migrations() <= applied.keys():
            return JsonResponse({"ready": False}, status=503)
    except Exception:
        return JsonResponse({"ready": False}, status=503)
    return JsonResponse({"ready": True})


@require_GET
def portal_session(request):
    user = resolve_portal_user(request)
    return JsonResponse(
        {"authenticated": user is not None},
        status=200 if user is not None else 401,
        headers={"Cache-Control": "no-store"},
    )


@csrf_exempt
@require_POST
@require_internal_secret
def register_account(request):
    payload, err = _json_body(request)
    if err:
        return err

    email = (payload.get("email") or "").strip().lower()
    full_name = (payload.get("name") or "").strip()
    reg_id = (payload.get("reg_id") or "").strip().upper() or None
    password = payload.get("password") or ""
    requested_role = (payload.get("role") or Role.STUDENT).strip().lower()
    ip, ua = _client_meta(payload, request)

    if not email or not full_name or len(password) < 8:
        return JsonResponse({"error": "Valid email, full name, and 8+ character password are required."}, status=400)
    if payload.get("dpdp_consent") is not True:
        return JsonResponse({"error": "The registration privacy notice must be accepted."}, status=400)
    notice = settings.REGISTRATION_NOTICE_VERSION
    if not 0 < len(notice) <= 64:
        return JsonResponse({"error": "Self-registration is unavailable."}, status=503)
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"error": "Enter a valid email address."}, status=400)

    # Prevent privilege escalation on public self-registration; privileged roles are assigned in Django Admin.
    role = requested_role if requested_role in SELF_SIGNUP_ROLES else Role.STUDENT

    try:
        with transaction.atomic():
            now = timezone.now()
            if StaffInvitation.objects.select_for_update(of=("self",)).filter(
                email=email, closed_at__isnull=True, expires_at__gt=now,
            ).first():
                return JsonResponse({"error": "Use the institution's staff sign-in route for this account."}, status=409)
            user = User.objects.create_user(
                email=email,
                password=password,
                full_name=full_name,
                reg_id=reg_id,
                role=role,
                auth_provider=AuthProvider.PASSWORD,
                email_verified=False,
                last_login=now,
                last_login_ip=ip,
                last_login_provider=AuthProvider.PASSWORD,
                login_count=1,
            )
            EnrollmentConsent.objects.create(user=user, notice_version=notice, request_id=request.request_id)
            UserProfile.objects.get_or_create(user=user)
            OnboardingVerification.objects.get_or_create(
                user=user,
                defaults={
                    "status": OnboardingVerification.Status.PENDING,
                    "kyc_status": OnboardingVerification.KycStatus.UNVERIFIED,
                },
            )
            _audit(
                "REGISTER",
                "success",
                user=user,
                provider=AuthProvider.PASSWORD,
                ip_address=ip,
                user_agent=ua,
                detail="Account registered via auth gateway.",
            )
    except IntegrityError:
        _audit(
            "REGISTER",
            "denied",
            email_attempted=email,
            role=role,
            provider=AuthProvider.PASSWORD,
            ip_address=ip,
            user_agent=ua,
            detail="Duplicate email or registration ID.",
        )
        return JsonResponse({"error": "An account with that email or registration ID already exists."}, status=409)

    return JsonResponse({"user": user.to_claims()}, status=201)


@csrf_exempt
@require_POST
@require_internal_secret
@transaction.atomic
def verify_credentials(request):
    payload, err = _json_body(request)
    if err:
        return err

    identifier = (payload.get("identifier") or "").strip()
    password = payload.get("password") or ""
    ip, ua = _client_meta(payload, request)

    if not identifier or not password:
        return JsonResponse({"error": "Identifier and password are required."}, status=400)

    normalized_email = identifier.lower()
    user = _find_user_by_identifier(identifier, for_update=True, active_only=False)
    now = timezone.now()
    if user and user.password_locked_until and user.password_locked_until > now:
        return JsonResponse(
            {"error": "Too many password attempts. Try again later or use account recovery."},
            status=429,
            headers={"Retry-After": str(max(1, int((user.password_locked_until - now).total_seconds())))},
        )

    valid = False
    if user and user.is_active and user.has_usable_password():
        valid = user.check_password(password)
    else:
        make_password(password)

    if not valid:
        if user and user.is_active and user.has_usable_password() and (not is_privileged_user(user) or is_pilot_seed_account(user)):
            if user.password_locked_until:
                user.password_failed_attempts = 0
                user.password_locked_until = None
            user.password_failed_attempts += 1
            if user.password_failed_attempts >= MAX_PASSWORD_FAILURES:
                user.password_locked_until = now + PASSWORD_LOCK_DURATION
            user.save(update_fields=["password_failed_attempts", "password_locked_until", "updated_at"])
        _audit(
            "LOGIN_FAILED",
            "failed",
            user=user,
            email_attempted=normalized_email,
            provider=AuthProvider.PASSWORD,
            ip_address=ip,
            user_agent=ua,
            detail="Invalid credentials or inactive account.",
        )
        return JsonResponse({"error": "Invalid email/registration ID or password."}, status=401)

    if is_privileged_user(user) and not is_pilot_seed_account(user):
        _audit(
            "LOGIN_FAILED",
            "denied",
            user=user,
            email_attempted=normalized_email,
            provider=AuthProvider.PASSWORD,
            ip_address=ip,
            user_agent=ua,
            detail="Privileged staff account denied password sign-in; institutional SSO with MFA required.",
        )
        return JsonResponse(
            {"error": "Staff, reviewer, committee, and administrator accounts must sign in using institutional SSO with MFA."},
            status=403,
        )

    user.last_login = now
    user.last_login_ip = ip
    user.last_login_provider = AuthProvider.PASSWORD
    user.login_count = (user.login_count or 0) + 1
    user.password_failed_attempts = 0
    user.password_locked_until = None
    user.save(update_fields=[
        "last_login", "last_login_ip", "last_login_provider", "login_count",
        "password_failed_attempts", "password_locked_until", "updated_at",
    ])
    _audit(
        "LOGIN_SUCCESS",
        "success",
        user=user,
        provider=AuthProvider.PASSWORD,
        ip_address=ip,
        user_agent=ua,
        detail="Password login succeeded.",
    )
    return JsonResponse({"user": user.to_claims()})


@csrf_exempt
@require_POST
@require_internal_secret
def sync_oidc_user(request):
    payload, err = _json_body(request)
    if err:
        return err

    subject = (payload.get("sub") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    full_name = (payload.get("name") or "").strip() or email.split("@")[0]
    given_name = (payload.get("given_name") or "").strip()[:80]
    family_name = (payload.get("family_name") or "").strip()[:80]
    nickname = (payload.get("nickname") or "").strip()[:80]
    picture_url = (payload.get("picture") or "").strip()[:500]
    oidc_issuer = (payload.get("iss") or "").strip()[:255]
    oidc_acr = (payload.get("acr") or "").strip()[:120]
    raw_groups = payload.get("groups")
    oidc_groups = [str(g) for g in raw_groups if str(g).strip()] if isinstance(raw_groups, list) else []
    auth_time_raw = payload.get("auth_time")
    oidc_auth_at = None
    if isinstance(auth_time_raw, (int, float)) and auth_time_raw > 0:
        oidc_auth_at = datetime.fromtimestamp(int(auth_time_raw), tz=dt_timezone.utc)
    default_role = (payload.get("primary_role") or Role.STUDENT).strip().lower()
    tenant_id = (payload.get("tenant_id") or "lpu-main").strip() or "lpu-main"
    ip, ua = _client_meta(payload, request)

    if not subject or not email or not oidc_issuer:
        return JsonResponse({"error": "OIDC issuer, subject, and email are required."}, status=400)
    if settings.OIDC_ISSUER and oidc_issuer != settings.OIDC_ISSUER:
        return JsonResponse({"error": "OIDC issuer is not trusted."}, status=403)
    if Institution.objects.filter(pk=tenant_id, active=False).exists():
        return JsonResponse({"error": "Institutional access is disabled."}, status=403)
    if default_role not in Role.values:
        default_role = Role.STUDENT

    now = timezone.now()
    with transaction.atomic():
        user = User.objects.select_for_update().filter(oidc_issuer=oidc_issuer, oidc_subject=subject).first()
        autolinked = False
        if not user:
            existing = User.objects.select_for_update().filter(email=email).first()
            if existing is not None:
                can_autolink_pilot = (
                    is_pilot_seed_account(existing)
                    and not existing.oidc_subject
                    and existing.tenant_id == tenant_id
                    and (not is_privileged_user(existing) or (bool(settings.OIDC_REQUIRED_ACR) and oidc_acr == settings.OIDC_REQUIRED_ACR))
                )
                if not can_autolink_pilot:
                    _audit(
                        "OIDC_LINK_REQUIRED",
                        "denied",
                        email_attempted=email,
                        provider=AuthProvider.OIDC,
                        ip_address=ip,
                        user_agent=ua,
                        detail=f"Unlinked existing account matched email for issuer={oidc_issuer}. Explicit linking required.",
                    )
                    return JsonResponse(
                        {
                            "error": "An existing account uses this email address and requires explicit SSO linking.",
                            "link_required": True,
                        },
                        status=409,
                    )
                user = existing
                user.oidc_issuer = oidc_issuer
                user.oidc_subject = subject
                user.auth_provider = AuthProvider.HYBRID if user.has_usable_password() else AuthProvider.OIDC
                autolinked = True
        if user:
            if user.tenant_id != tenant_id:
                return JsonResponse({"error": "This external identity belongs to another institution."}, status=403)
            if not user.is_active:
                _audit(
                    "OIDC_LOGIN",
                    "denied",
                    user=user,
                    provider=AuthProvider.OIDC,
                    ip_address=ip,
                    user_agent=ua,
                    detail="Inactive user denied at OIDC callback.",
                )
                return JsonResponse({"error": "Account is deactivated."}, status=403)
            update_fields = [
                "last_login",
                "last_login_ip",
                "last_login_provider",
                "login_count",
                "email_verified",
                "oidc_groups",
                "last_oidc_acr",
                "last_oidc_auth_at",
                "updated_at",
            ]
            if autolinked:
                update_fields.extend(["oidc_issuer", "oidc_subject", "auth_provider"])
            user.last_login = now
            user.last_login_ip = ip
            user.last_login_provider = AuthProvider.OIDC
            user.login_count = (user.login_count or 0) + 1
            user.email_verified = True
            if oidc_groups:
                user.oidc_groups = oidc_groups
            if oidc_acr:
                user.last_oidc_acr = oidc_acr
            if oidc_auth_at:
                user.last_oidc_auth_at = oidc_auth_at
            if given_name and not user.given_name:
                user.given_name = given_name
                update_fields.append("given_name")
            if family_name and not user.family_name:
                user.family_name = family_name
                update_fields.append("family_name")
            if nickname and not user.nickname:
                user.nickname = nickname
                update_fields.append("nickname")
            if picture_url:
                user.picture_url = picture_url
                update_fields.append("picture_url")
            if full_name and not user.full_name:
                user.full_name = full_name[:160]
                update_fields.append("full_name")
            user.save(update_fields=update_fields)
        else:
            invite = None
            if default_role in (Role.REVIEWER, Role.COMMITTEE, Role.ADMIN):
                invite = StaffInvitation.objects.select_for_update(of=("self",)).filter(
                    institution_id=tenant_id, institution__active=True, email=email, role=default_role,
                    closed_at__isnull=True, expires_at__gt=now,
                ).first()
                if invite is None or not settings.OIDC_REQUIRED_ACR or oidc_acr != settings.OIDC_REQUIRED_ACR:
                    return JsonResponse({"error": "An active institutional invitation and staff assurance are required."}, status=403)
            user = User.objects.create_user(
                email=email,
                password=None,
                full_name=full_name[:160],
                given_name=given_name,
                family_name=family_name,
                nickname=nickname,
                picture_url=picture_url,
                role=default_role,
                auth_provider=AuthProvider.OIDC,
                oidc_issuer=oidc_issuer,
                oidc_subject=subject,
                oidc_groups=oidc_groups,
                last_oidc_acr=oidc_acr,
                last_oidc_auth_at=oidc_auth_at,
                tenant_id=tenant_id[:64],
                email_verified=True,
                last_login=now,
                last_login_ip=ip,
                last_login_provider=AuthProvider.OIDC,
                login_count=1,
            )
            if invite:
                invite.accepted_by, invite.closed_at = user, now
                invite.save(update_fields=["accepted_by", "closed_at"])
                InstitutionEvent.objects.create(
                    institution_id=invite.institution_id, actor=user, resource_id=str(invite.pk),
                    kind="staff.invitation_accepted", request_id=request.request_id,
                )

        _audit(
            "OIDC_LOGIN",
            "success",
            user=user,
            provider=AuthProvider.OIDC,
            ip_address=ip,
            user_agent=ua,
            detail=f"OIDC SSO login synchronized (sub={subject}, acr={oidc_acr or 'none'}).",
        )

    return JsonResponse({"user": user.to_claims()})


@csrf_exempt
@require_POST
@require_internal_secret
def link_oidc_account(request):
    """Explicitly link an existing account to an OIDC (issuer, subject) pair."""
    payload, err = _json_body(request)
    if err:
        return err

    subject = (payload.get("sub") or "").strip()
    oidc_issuer = (payload.get("iss") or "").strip()[:255]
    email = (payload.get("email") or "").strip().lower()
    password = payload.get("password") or ""
    admin_verified = bool(payload.get("admin_verified", False))
    ip, ua = _client_meta(payload, request)

    if not subject or not oidc_issuer or not email:
        return JsonResponse({"error": "OIDC issuer, subject, and email are required."}, status=400)
    if settings.OIDC_ISSUER and oidc_issuer != settings.OIDC_ISSUER:
        return JsonResponse({"error": "OIDC issuer is not trusted."}, status=403)

    with transaction.atomic():
        conflict = User.objects.filter(oidc_issuer=oidc_issuer, oidc_subject=subject).exclude(email=email).first()
        if conflict:
            return JsonResponse({"error": "This external identity is already bound to another account."}, status=409)

        user = User.objects.select_for_update().filter(email=email, is_active=True).first()
        if not user:
            return JsonResponse({"error": "Active account not found for linking."}, status=404)

        if user.oidc_subject and (user.oidc_issuer != oidc_issuer or user.oidc_subject != subject):
            _audit(
                "OIDC_LINK",
                "denied",
                user=user,
                provider=AuthProvider.OIDC,
                ip_address=ip,
                user_agent=ua,
                detail="Account already bound to a different OIDC identity.",
            )
            return JsonResponse({"error": "Account is already linked to a different SSO identity."}, status=409)

        approver = resolve_portal_user(request) if admin_verified else None
        if admin_verified and (
            approver is None or approver.role != Role.ADMIN or approver.tenant_id != user.tenant_id or approver.id == user.id
        ):
            return JsonResponse({"error": "An independent institutional administrator must authorize linking."}, status=403)
        if not admin_verified:
            if is_privileged_user(user):
                return JsonResponse({"error": "Staff account linking requires administrator authorization."}, status=403)
            if not password or not user.check_password(password):
                _audit(
                    "OIDC_LINK",
                    "failed",
                    user=user,
                    provider=AuthProvider.OIDC,
                    ip_address=ip,
                    user_agent=ua,
                    detail="Password confirmation failed during OIDC account linking.",
                )
                return JsonResponse({"error": "Current password confirmation is invalid."}, status=401)

        user.oidc_issuer = oidc_issuer
        user.oidc_subject = subject
        user.email_verified = True
        if user.has_usable_password():
            user.auth_provider = AuthProvider.HYBRID
        user.save(update_fields=["oidc_issuer", "oidc_subject", "email_verified", "auth_provider", "updated_at"])
        _audit(
            "OIDC_LINK",
            "success",
            user=user,
            provider=AuthProvider.OIDC,
            ip_address=ip,
            user_agent=ua,
            detail=f"Linked OIDC identity; approver={approver.id}." if approver else "Linked OIDC identity after password confirmation.",
        )

    return JsonResponse({"linked": True, "user": user.to_claims()})


@csrf_exempt
@require_POST
@require_internal_secret
def record_gateway_logout(request):
    """Revoke a gateway session ID (and optionally all prior user tokens) immediately."""
    payload, err = _json_body(request)
    if err:
        return err

    sid = (payload.get("sid") or "").strip()[:128]
    user_id = (payload.get("user_id") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    revoke_all = bool(payload.get("revoke_all", False))
    if not sid:
        return JsonResponse({"error": "sid is required."}, status=400)
    ttl_seconds = int(payload.get("ttl_seconds") or 900)
    ttl_seconds = max(60, min(ttl_seconds, 86400))
    ip, ua = _client_meta(payload, request)

    user = None
    if user_id:
        user = User.objects.filter(id=uuid_value(user_id, "user_id")).first()
    if not user and email:
        user = User.objects.filter(email=email).first()

    now = timezone.now()
    if sid:
        RevokedGatewaySession.objects.filter(expires_at__lt=now).delete()
        RevokedGatewaySession.objects.update_or_create(
            sid=sid,
            defaults={"user": user, "expires_at": now + timedelta(seconds=ttl_seconds)},
        )
    if revoke_all and user:
        user.session_revoked_before = now
        user.save(update_fields=["session_revoked_before", "updated_at"])

    _audit(
        "LOGOUT",
        "success",
        user=user,
        email_attempted=email,
        provider="session",
        ip_address=ip,
        user_agent=ua,
        detail="Gateway session revoked across portals.",
    )
    return JsonResponse({"revoked": True})


@csrf_exempt
@require_POST
@require_internal_secret
@transaction.atomic
def request_password_reset(request):
    payload, err = _json_body(request)
    if err:
        return err

    identifier = (payload.get("identifier") or payload.get("email") or "").strip()
    ip, ua = _client_meta(payload, request)
    if not identifier:
        return JsonResponse({"error": "Email or registration ID is required."}, status=400)

    user = _find_user_by_identifier(identifier, for_update=True, active_only=True)
    if not user:
        _audit(
            "PASSWORD_RESET_REQUEST",
            "denied",
            email_attempted=identifier.lower(),
            provider=AuthProvider.PASSWORD,
            ip_address=ip,
            user_agent=ua,
            detail="Reset requested for unknown or inactive account.",
        )
        return JsonResponse({"issued": False})

    if is_privileged_user(user):
        _audit(
            "PASSWORD_RESET_REQUEST",
            "denied",
            user=user,
            email_attempted=user.email,
            provider=AuthProvider.OIDC,
            ip_address=ip,
            user_agent=ua,
            detail="Privileged accounts must recover access through the institutional IdP.",
        )
        return JsonResponse({"issued": False})

    if PasswordResetToken.objects.filter(user=user, created_at__gt=timezone.now() - RESET_REQUEST_COOLDOWN).exists():
        return JsonResponse({"issued": False})

    now = timezone.now()
    code = f"{secrets.randbelow(1_000_000):06d}"
    PasswordResetToken.objects.filter(user=user, used_at__isnull=True).update(used_at=now)
    PasswordResetToken.objects.create(
        user=user,
        code_hash=_hash_code(code),
        expires_at=now + timedelta(minutes=RESET_TTL_MINUTES),
    )
    outbox = queue_email_notification(
        to_email=user.email,
        template_name="password_reset",
        recipient_name=user.full_name,
        priority=EmailOutbox.PRIORITY_CRITICAL,
        secret=code,
        ttl_minutes=RESET_TTL_MINUTES,
    )
    _audit(
        "PASSWORD_RESET_REQUEST",
        "success",
        user=user,
        provider=AuthProvider.PASSWORD,
        ip_address=ip,
        user_agent=ua,
        detail="Recovery code issued to durable notification outbox.",
    )

    return JsonResponse(
        {
            "issued": True,
            "outbox_id": str(outbox.id),
            "expires_minutes": RESET_TTL_MINUTES,
        }
    )


@csrf_exempt
@require_POST
@require_internal_secret
def confirm_password_reset(request):
    payload, err = _json_body(request)
    if err:
        return err

    identifier = (payload.get("identifier") or payload.get("email") or "").strip()
    code = (payload.get("code") or "").strip()
    new_password = payload.get("new_password") or ""
    ip, ua = _client_meta(payload, request)

    if not identifier or not code or len(new_password) < 8:
        return JsonResponse({"error": "Account identifier, recovery code, and 8+ character password are required."}, status=400)

    email = identifier.lower()
    with transaction.atomic():
        user = _find_user_by_identifier(identifier, for_update=True, active_only=True)
        if user and is_privileged_user(user):
            _audit(
                "PASSWORD_RESET_CONFIRM",
                "denied",
                user=user,
                email_attempted=user.email,
                provider=AuthProvider.OIDC,
                ip_address=ip,
                user_agent=ua,
                detail="Privileged accounts cannot reset or bootstrap password authentication.",
            )
            return JsonResponse(
                {"error": "Privileged staff accounts must recover access through the institutional IdP."},
                status=403,
            )
        now = timezone.now()
        token = (
            PasswordResetToken.objects.select_for_update()
            .filter(user=user, used_at__isnull=True, expires_at__gt=now)
            .first()
            if user
            else None
        )
        if not token or token.attempts >= MAX_RESET_ATTEMPTS:
            _audit(
                "PASSWORD_RESET_CONFIRM",
                "failed",
                user=user,
                email_attempted=email,
                provider=AuthProvider.PASSWORD,
                ip_address=ip,
                user_agent=ua,
                detail="Missing, expired, or locked reset token.",
            )
            return JsonResponse({"error": "The recovery code is invalid or expired."}, status=400)

        if not hmac.compare_digest(token.code_hash, _hash_code(code)):
            token.attempts += 1
            if token.attempts >= MAX_RESET_ATTEMPTS:
                token.used_at = now
                token.save(update_fields=["attempts", "used_at"])
            else:
                token.save(update_fields=["attempts"])
            _audit(
                "PASSWORD_RESET_CONFIRM",
                "failed",
                user=user,
                email_attempted=email,
                provider=AuthProvider.PASSWORD,
                ip_address=ip,
                user_agent=ua,
                detail="Incorrect recovery code attempt.",
            )
            return JsonResponse({"error": "The recovery code is invalid or expired."}, status=400)

        user.set_password(new_password)
        user.session_revoked_before = now
        user.password_failed_attempts = 0
        user.password_locked_until = None
        fields = ["password", "session_revoked_before", "password_failed_attempts", "password_locked_until", "updated_at"]
        if user.auth_provider == AuthProvider.OIDC:
            user.auth_provider = AuthProvider.HYBRID
            fields.append("auth_provider")
        user.save(update_fields=fields)

        token.used_at = now
        token.save(update_fields=["used_at"])
        _audit(
            "PASSWORD_RESET_CONFIRM",
            "success",
            user=user,
            provider=AuthProvider.PASSWORD,
            ip_address=ip,
            user_agent=ua,
            detail="Password updated via recovery code.",
        )

    return JsonResponse({"reset": True})


@csrf_exempt
@require_POST
@require_internal_secret
def record_audit_event(request):
    payload, err = _json_body(request)
    if err:
        return err

    event_type = (payload.get("event_type") or "").strip().upper()
    outcome = (payload.get("outcome") or "success").strip().lower()
    email = (payload.get("email") or "").strip().lower()
    role = (payload.get("role") or "").strip().lower()
    provider = (payload.get("provider") or "").strip().lower()
    detail = (payload.get("detail") or "").strip()
    ip, ua = _client_meta(payload, request)

    if not event_type:
        return JsonResponse({"error": "event_type is required."}, status=400)

    user = User.objects.filter(email=email).first() if email else None
    _audit(
        event_type[:48],
        outcome[:24],
        user=user,
        email_attempted=email,
        role=role,
        provider=provider,
        ip_address=ip,
        user_agent=ua,
        detail=detail,
    )
    return JsonResponse({"recorded": True}, status=201)


@csrf_exempt
@require_POST
@require_internal_secret
def accept_staff_invitation(request):
    """Redeem an active Admin StaffInvitation with password setup and onboarding ID verification."""
    payload, err = _json_body(request)
    if err:
        return err

    email = (payload.get("email") or "").strip().lower()
    full_name = (payload.get("name") or "").strip()
    password = payload.get("password") or ""
    invite_code = (payload.get("invite_code") or payload.get("code") or "").strip().upper()
    ip, ua = _client_meta(payload, request)

    if not email or not full_name or len(password) < 8:
        return JsonResponse({"error": "Valid email, full name, and 8+ character password are required."}, status=400)

    with transaction.atomic():
        now = timezone.now()
        invite = (
            StaffInvitation.objects.select_for_update(of=("self",))
            .filter(email=email, closed_at__isnull=True, expires_at__gt=now)
            .first()
        )
        if invite is None or invite.role not in (Role.REVIEWER, Role.COMMITTEE):
            return JsonResponse({"error": "No active staff invitation found for this email."}, status=404)
        if invite.invite_code:
            if not invite_code:
                return JsonResponse({"error": "Enter the verification code sent to your invited email."}, status=400)
            if not hmac.compare_digest(invite_code, invite.invite_code.upper()):
                return JsonResponse({"error": "Invalid invitation verification code."}, status=403)
        if User.objects.filter(email=email).exists():
            return JsonResponse({"error": "An account already exists for this email."}, status=409)

        user = User.objects.create_user(
            email=email,
            password=password,
            full_name=full_name[:160],
            role=invite.role,
            tenant_id=invite.institution_id,
            auth_provider=AuthProvider.PASSWORD,
            email_verified=True,
            is_staff=True,
            last_login=now,
            last_login_ip=ip,
            last_login_provider=AuthProvider.PASSWORD,
            login_count=1,
        )
        UserProfile.objects.get_or_create(user=user)
        OnboardingVerification.objects.get_or_create(
            user=user,
            defaults={
                "status": OnboardingVerification.Status.PENDING,
                "kyc_status": OnboardingVerification.KycStatus.UNVERIFIED,
            },
        )
        invite.accepted_by = user
        invite.closed_at = now
        invite.save(update_fields=["accepted_by", "closed_at"])
        InstitutionEvent.objects.create(
            institution_id=invite.institution_id,
            actor=user,
            resource_id=str(invite.pk),
            kind="staff.invitation_accepted",
            request_id=request.request_id,
        )
        _audit(
            "STAFF_INVITE_ACCEPT",
            "success",
            user=user,
            role=user.role,
            provider=AuthProvider.PASSWORD,
            ip_address=ip,
            user_agent=ua,
            detail="Invited staff account created and queued for onboarding ID verification.",
        )

    return JsonResponse({"user": user.to_claims()}, status=201)
