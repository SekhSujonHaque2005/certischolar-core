"""Lightweight HS256 JWT and Django session authentication helpers for portal APIs."""
import base64
import hashlib
import hmac
import json
import time
from functools import wraps

from django.conf import settings
from django.http import JsonResponse

from .models import User


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    padding = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + padding)


def encode_hs256_jwt(user: User, secret: str, ttl_seconds: int = 3600) -> str:
    now = int(time.time())
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url_encode(
        json.dumps(
            {
                "sub": str(user.id),
                "user_id": str(user.id),
                "tenant_id": user.tenant_id,
                "email": user.email,
                "name": user.full_name,
                "primary_role": user.role,
                "roles": [user.role],
                "iat": now,
                "exp": now + ttl_seconds,
            },
            separators=(",", ":"),
        ).encode()
    )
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
    email = (claims.get("email") or "").strip().lower()
    user = None
    if user_id:
        try:
            user = User.objects.filter(id=user_id, is_active=True).first()
        except Exception:
            user = None
    if not user and email:
        user = User.objects.filter(email=email, is_active=True).first()
    return user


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
