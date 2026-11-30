"""Shared tenant, permission, concurrency, and audit controls."""

from datetime import date
from hashlib import sha256

from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404

from certischolar.api import APIError

from .models import Institution, InstitutionEvent

LEGACY_TENANT = "lpu-main"


def institution(request, *, lock=False):
    tenants = Institution.objects.filter(active=True)
    if lock:
        tenants = tenants.select_for_update()
    return get_object_or_404(tenants, pk=request.portal_user.tenant_id)


def require_permission(user, permission):
    if not user.has_perm(permission):
        raise APIError(403, "This action requires a separate institutional permission.")


def tenant_schemes(tenant_id):
    return Q(institution_id=tenant_id) | Q(institution__isnull=True)


def audit(request, kind, resource, *, reason="", **details):
    return record_event(request.portal_user, request.request_id, kind, resource, reason=reason, **details)


def record_event(actor, request_id, kind, resource, *, reason="", **details):
    return InstitutionEvent.objects.create(
        institution_id=actor.tenant_id, actor=actor, kind=kind,
        resource_id=str(resource), reason=reason, details=details, request_id=request_id,
    )


def revision(row):
    value = f"{row.pk}:{row.updated_at.isoformat()}"
    return '"' + sha256(value.encode()).hexdigest() + '"'


def require_revision(request, row):
    check_revision(request.headers.get("If-Match"), row)


def check_revision(supplied, row):
    if not supplied:
        raise APIError(428, "If-Match is required.")
    if supplied != revision(row):
        raise APIError(412, "This record changed. Read the latest version and retry.")


def resource(row, serialize, *, status=200, location=None):
    response = JsonResponse(serialize(row), status=status, headers={"ETag": revision(row)})
    if location is not None:
        response["Location"] = location
    return response


def date_value(value, name):
    if isinstance(value, str) and len(value) == 10:
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        except ValueError:
            pass
    raise APIError(400, f"{name} must be an ISO date (YYYY-MM-DD).")
