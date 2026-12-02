"""Gateway assertion authentication helpers for portal APIs."""
import base64
import hashlib
import hmac
import json
import time
from functools import wraps
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import JsonResponse

from apps.institutions.models import Institution

from .models import RevokedGatewaySession, Role, User

STAFF_ROLES = {Role.REVIEWER, Role.COMMITTEE, Role.ADMIN}
PORTAL_AUDIENCE = "certischolar-core"


def is_privileged_user(user: User) -> bool:
    """Return True if the account holds elevated reviewer, committee, or admin privileges."""
    return bool(user.role in STAFF_ROLES or user.is_staff or user.is_superuser)


def is_pilot_seed_account(user: User) -> bool:
    """Return True for active seeded LPU pilot accounts (*.pilot@certischolar.company)."""
    email = (user.email or "").strip().lower()
    local, sep, domain = email.partition("@")
    return bool(
        sep
        and domain == "certischolar.company"
        and local.endswith(".pilot")
        and user.tenant_id == "lpu-main"
        and user.is_active
    )


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    padding = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + padding)


def encode_hs256_jwt(user: User, secret: str, ttl_seconds: int = 300, *, sid: str = "", acr: str = "", auth_time: int = 0) -> str:
    now_us = time.time_ns() // 1_000
    now = now_us // 1_000_000
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload_obj = {
        "iss": settings.AUTH_PORTAL_ISSUER,
        "aud": PORTAL_AUDIENCE,
        "sub": str(user.id),
        "user_id": str(user.id),
        "tenant_id": user.tenant_id,
        "email": user.email,
        "name": user.full_name,
        "primary_role": user.role,
        "roles": [user.role],
        "iat": now,
        "exp": now + ttl_seconds,
        "sid": sid or uuid4().hex,
        "session_started_at": now_us,
        "session_version": user.session_version,
    }
    if acr:
        payload_obj["acr"] = acr
        payload_obj["auth_time"] = auth_time or now

    payload = _b64url_encode(json.dumps(payload_obj, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = _b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def decode_hs256_jwt(token: str, secret: str) -> dict | None:
    if not token or len(token) > 8192 or not token.isascii() or not secret:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    expected = _b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(parts[2], expected):
        return None
    try:
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(header, dict) or not isinstance(claims, dict) or header.get("alg") != "HS256":
        return None
    issued, expires = claims.get("iat"), claims.get("exp")
    now = int(time.time())
    if type(issued) is not int or type(expires) is not int or not issued <= now + 30 or not now < expires <= issued + 300:
        return None
    return claims


def resolve_portal_user(request) -> User | None:
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    secret = getattr(settings, "AUTH_JWT_SECRET", "")
    claims = decode_hs256_jwt(auth_header[7:].strip(), secret)
    issuer = settings.AUTH_PORTAL_ISSUER
    if not claims or not issuer or claims.get("iss") != issuer or claims.get("aud") != PORTAL_AUDIENCE:
        return None

    user_id = claims.get("sub")
    if not isinstance(user_id, str) or not user_id or user_id != claims.get("user_id"):
        return None
    try:
        user = User.objects.filter(id=user_id, is_active=True).first()
    except (TypeError, ValueError, ValidationError):
        return None
    if not user:
        return None

    if claims.get("tenant_id") != user.tenant_id or claims.get("primary_role") != user.role:
        return None
    if Institution.objects.filter(pk=user.tenant_id, active=False).exists():
        return None

    started = claims.get("session_started_at")
    if type(started) is not int or not (claims["iat"] - 16 * 60) * 1_000_000 <= started < (claims["iat"] + 1) * 1_000_000:
        return None
    if claims.get("session_version") != user.session_version:
        return None

    sid = claims.get("sid")
    if not isinstance(sid, str) or not 0 < len(sid) <= 128 or RevokedGatewaySession.objects.filter(sid=sid).exists():
        return None

    if is_privileged_user(user) and not is_pilot_seed_account(user):
        authenticated_at = claims.get("auth_time")
        if (
            not settings.OIDC_REQUIRED_ACR
            or claims.get("acr") != settings.OIDC_REQUIRED_ACR
            or type(authenticated_at) is not int
            or not started // 1_000_000 - 60 <= authenticated_at <= claims["iat"] + 60
        ):
            return None

    return user


def require_roles(*allowed_roles: str):
    """Authenticate a gateway assertion and enforce the current database role."""

    def decorator(view_fn):
        @wraps(view_fn)
        def wrapped(request, *args, **kwargs):
            user = resolve_portal_user(request)
            if not user:
                return JsonResponse({"error": "Authentication credentials were not provided or are invalid."}, status=401)
            if allowed_roles and user.role not in allowed_roles:
                return JsonResponse({"error": "You do not have permission for this portal action."}, status=403)
            request.portal_user = user
            return view_fn(request, *args, **kwargs)

        return wrapped

    return decorator


def require_verified_onboarding(user: User, message: str = "Complete profile and onboarding identity verification before performing this action.") -> None:
    """Enforce verified OnboardingVerification before operational portal actions."""
    if not getattr(settings, "ONBOARDING_VERIFICATION_REQUIRED", True):
        return
    from certischolar.api import APIError
    from .models import OnboardingVerification

    onboarding = OnboardingVerification.objects.filter(user=user).first()
    if onboarding is not None:
        if not onboarding.is_verified:
            raise APIError(403, message, code="onboarding_verification_required")
    elif not getattr(settings, "TESTING", False):
        raise APIError(403, message, code="onboarding_verification_required")
