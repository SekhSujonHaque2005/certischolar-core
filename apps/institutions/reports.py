"""Controlled, tenant-filtered reporting and audited CSV exports."""

import csv

from django.db.models import Count
from django.http import HttpResponse
from django.views.decorators.http import require_GET

from apps.documents.models import Application
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from certischolar.api import APIError, page, text_value

from .models import InstitutionEvent
from .operations import audit, date_value, institution, require_permission

EXPORT_PERMISSION = "institutions.export_institution_audit"
EXPORT_LIMIT = 10_000


def funnel_rows(request):
    tenant = institution(request)
    rows = Application.objects.filter(applicant__tenant_id=tenant.pk)
    if code := text_value(request.GET, "scheme_code", 64):
        rows = rows.filter(scheme__code=code)
    if cycle := text_value(request.GET, "cycle", 32):
        rows = rows.filter(scheme__academic_cycle=cycle)
    return rows.values("scheme__code", "scheme__academic_cycle", "status").annotate(total=Count("pk")).order_by(
        "scheme__code", "scheme__academic_cycle", "status",
    )


@require_GET
@require_roles(Role.ADMIN)
def funnel(request):
    return page(request, funnel_rows(request), lambda row: {
        "schemeCode": row["scheme__code"], "cycle": row["scheme__academic_cycle"],
        "status": row["status"], "count": row["total"],
    })


def csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "-", "+", "@")):
        return "'" + value
    return value


def export(request, name, columns, rows):
    response = HttpResponse(content_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{name}.csv"',
    })
    writer = csv.writer(response)
    writer.writerow(columns)
    count = 0
    for row in rows.iterator(chunk_size=500):
        if count >= EXPORT_LIMIT:
            raise APIError(422, "Narrow the export filters to at most 10000 rows.")
        writer.writerow([csv_cell(value) for value in row])
        count += 1
    audit(request, "report.exported", name, rowCount=count)
    return response


@require_GET
@require_roles(Role.ADMIN)
def export_funnel(request):
    require_permission(request.portal_user, EXPORT_PERMISSION)
    data = funnel_rows(request).values_list("scheme__code", "scheme__academic_cycle", "status", "total")[:EXPORT_LIMIT + 1]
    return export(request, "scheme-funnel", ("scheme_code", "cycle", "status", "count"), data)


@require_GET
@require_roles(Role.ADMIN)
def export_audit(request):
    require_permission(request.portal_user, EXPORT_PERMISSION)
    tenant = institution(request)
    start = date_value(request.GET.get("from"), "from")
    end = date_value(request.GET.get("to"), "to")
    if not 0 <= (end - start).days <= 31:
        raise APIError(400, "Select an inclusive audit date range of at most 32 days.")
    rows = InstitutionEvent.objects.filter(
        institution=tenant, created_at__date__gte=start, created_at__date__lte=end,
    ).values_list("pk", "created_at", "kind", "actor_id", "resource_id", "request_id")[:EXPORT_LIMIT + 1]
    return export(request, "institutional-audit", ("id", "time", "kind", "actor_id", "resource_id", "request_id"), rows)
