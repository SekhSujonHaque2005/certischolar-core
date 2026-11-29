"""Internal gateway API endpoints bridging certischolar-auth to Django DB and Admin."""
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone as dt_timezone
from functools import wraps

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.notifications.models import EmailOutbox
from apps.notifications.publisher import queue_email_notification

from .models import AuthAuditEvent, AuthProvider, PasswordResetToken, Role, User

RESET_TTL_MINUTES = 10
MAX_RESET_ATTEMPTS = 5
SELF_SIGNUP_ROLES = {Role.STUDENT, Role.AGENCY}


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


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
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, JsonResponse({"error": "Invalid JSON payload."}, status=400)
    if not isinstance(data, dict):
        return None, JsonResponse({"error": "JSON object required."}, status=400)
    return data, None


def _client_meta(payload: dict, request) -> tuple[str | None, str]:
    ip = (payload.get("client_ip") or "").strip() or None
    if not ip:
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        ip = (forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")) or None
    ua = (payload.get("user_agent") or request.META.get("HTTP_USER_AGENT") or "").strip()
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
def healthz(request):
    return JsonResponse(
        {
            "status": "UP",
            "service": "certischolar-core",
            "timestamp": timezone.now().isoformat(),
        }
    )


@require_GET
def readyz(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        return JsonResponse({"ready": False}, status=503)
    return JsonResponse({"ready": True})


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
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"error": "Enter a valid email address."}, status=400)

    # Prevent privilege escalation on public self-registration; privileged roles are assigned in Django Admin.
    role = requested_role if requested_role in SELF_SIGNUP_ROLES else Role.STUDENT

    try:
        with transaction.atomic():
            now = timezone.now()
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
    normalized_reg = identifier.upper()
    user = User.objects.filter(Q(email=normalized_email) | Q(reg_id=normalized_reg)).first()

    if not user or not user.is_active or not user.check_password(password):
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

    user.last_login = timezone.now()
    user.last_login_ip = ip
    user.last_login_provider = AuthProvider.PASSWORD
    user.login_count = (user.login_count or 0) + 1
    user.save(update_fields=["last_login", "last_login_ip", "last_login_provider", "login_count", "updated_at"])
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

    if not subject or not email:
        return JsonResponse({"error": "OIDC subject and email are required."}, status=400)
    if default_role not in Role.values:
        default_role = Role.STUDENT

    now = timezone.now()
    with transaction.atomic():
        user = User.objects.filter(oidc_subject=subject).first() or User.objects.filter(email=email).first()
        if user:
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
                "oidc_issuer",
                "oidc_groups",
                "last_oidc_acr",
                "last_oidc_auth_at",
                "updated_at",
            ]
            user.last_login = now
            user.last_login_ip = ip
            user.last_login_provider = AuthProvider.OIDC
            user.login_count = (user.login_count or 0) + 1
            user.email_verified = True
            if oidc_issuer:
                user.oidc_issuer = oidc_issuer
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
            if not user.oidc_subject:
                user.oidc_subject = subject
                update_fields.append("oidc_subject")
            if user.has_usable_password() and user.auth_provider == AuthProvider.PASSWORD:
                user.auth_provider = AuthProvider.HYBRID
                update_fields.append("auth_provider")
            if full_name and not user.full_name:
                user.full_name = full_name[:160]
                update_fields.append("full_name")
            user.save(update_fields=update_fields)
        else:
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
def request_password_reset(request):
    payload, err = _json_body(request)
    if err:
        return err

    identifier = (payload.get("identifier") or payload.get("email") or "").strip()
    ip, ua = _client_meta(payload, request)
    if not identifier:
        return JsonResponse({"error": "Email or registration ID is required."}, status=400)

    user = User.objects.filter(
        Q(email=identifier.lower()) | Q(reg_id=identifier.upper()),
        is_active=True,
    ).first()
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

    code = f"{secrets.randbelow(1_000_000):06d}"
    with transaction.atomic():
        PasswordResetToken.objects.filter(user=user, used_at__isnull=True).update(used_at=timezone.now())
        PasswordResetToken.objects.create(
            user=user,
            code_hash=_hash_code(code),
            expires_at=timezone.now() + timedelta(minutes=RESET_TTL_MINUTES),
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
            detail="Recovery code issued.",
        )

    return JsonResponse(
        {
            "issued": True,
            "outbox_id": str(outbox.id),
            "email": user.email,
            "name": user.full_name,
            "code": code,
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
    now = timezone.now()
    with transaction.atomic():
        user = User.objects.filter(
            Q(email=email) | Q(reg_id=identifier.upper()),
            is_active=True,
        ).first()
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
        if user.auth_provider == AuthProvider.OIDC:
            user.auth_provider = AuthProvider.HYBRID
            user.save(update_fields=["password", "auth_provider", "updated_at"])
        else:
            user.save(update_fields=["password", "updated_at"])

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
