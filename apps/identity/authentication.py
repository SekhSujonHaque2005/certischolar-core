"""Lightweight HS256 JWT and Django session authentication helpers for portal APIs."""
import base64
import hashlib
import hmac
import json
import time
from functools import wraps

from django.conf import settings
from django.http import JsonResponse

from .models import RevokedGatewaySession, Role, User

STAFF_ROLES = {Role.REVIEWER, Role.COMMITTEE, Role.ADMIN}


def is_privileged_user(user: User) -> bool:
    """Return True if the account holds elevated reviewer, committee, or admin privileges."""
    return bool(user.role in STAFF_ROLES or user.is_staff or user.is_superuser)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    padding = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + padding)


def encode_hs256_jwt(user: User, secret: str, ttl_seconds: int = 3600, *, sid: str = "", acr: str = "", auth_time: int = 0) -> str:
    now = int(time.time())
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload_obj = {
        "sub": str(user.id),
        "user_id": str(user.id),
        "tenant_id": user.tenant_id,
        "email": user.email,
        "name": user.full_name,
        "primary_role": user.role,
        "roles": [user.role],
        "iat": now,
        "exp": now + ttl_seconds,
    }
    if sid:
        payload_obj["sid"] = sid
    if acr or user.last_oidc_acr:
        payload_obj["acr"] = acr or user.last_oidc_acr
    if auth_time or user.last_oidc_auth_at:
        payload_obj["auth_time"] = auth_time or int(user.last_oidc_auth_at.timestamp())

    payload = _b64url_encode(json.dumps(payload_obj, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = _b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def decode_hs256_jwt(token: str, secret: str) -> dict | None:
    if not token or not secret:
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
    except Exception:
        return None
    if header.get("alg") != "HS256" or int(claims.get("exp", 0)) < int(time.time()):
        return None
    return claims


def resolve_portal_user(request) -> User | None:
    if getattr(request, "user", None) and request.user.is_authenticated and request.user.is_active:
        return request.user

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    secret = getattr(settings, "AUTH_JWT_SECRET", "")
    claims = decode_hs256_jwt(auth_header[7:].strip(), secret)
    if not claims:
        return None

    user_id = (claims.get("user_id") or claims.get("sub") or "").strip()
    if not user_id:
        return None
    try:
        user = User.objects.filter(id=user_id, is_active=True).first()
    except Exception:
        return None
    if not user:
        return None

    token_tenant = (claims.get("tenant_id") or "").strip()
    if not token_tenant or token_tenant != user.tenant_id:
        return None

    iat = int(claims.get("iat") or 0)
    if user.session_revoked_before and iat < int(user.session_revoked_before.timestamp()):
        return None

    sid = (claims.get("sid") or "").strip()
    if sid and RevokedGatewaySession.objects.filter(sid=sid).exists():
        return None

    if is_privileged_user(user):
        token_acr = (claims.get("acr") or "").strip()
        required_acr = (getattr(settings, "OIDC_REQUIRED_ACR", "") or "").strip()
        if not token_acr or (required_acr and token_acr != required_acr):
            return None

    return user


def scope_tenant(queryset, user: User, field: str = "applicant__tenant_id"):
    """Restrict portal queries to the caller's tenant unless superuser."""
    if getattr(user, "is_superuser", False):
        return queryset
    return queryset.filter(**{field: user.tenant_id})


def enforce_tenant_access(user: User, owner_tenant_id: str) -> JsonResponse | None:
    """Return a 403 JSON error if a non-superuser accesses another tenant's record."""
    if getattr(user, "is_superuser", False):
        return None
    if owner_tenant_id != user.tenant_id:
        return JsonResponse({"error": "Cross-tenant access denied."}, status=403)
    return None


def require_roles(*allowed_roles: str):
    """Authenticate via Django session or Bearer HS256 JWT and enforce allowed roles."""

    def decorator(view_fn):
        @wraps(view_fn)
        def wrapped(request, *args, **kwargs):
            user = resolve_portal_user(request)
            if not user:
                return JsonResponse({"error": "Authentication credentials were not provided or are invalid."}, status=401)
            if allowed_roles and user.role not in allowed_roles and not user.is_superuser:
                return JsonResponse({"error": "You do not have permission for this portal action."}, status=403)
            request.portal_user = user
            return view_fn(request, *args, **kwargs)

        return wrapped

    return decorator
