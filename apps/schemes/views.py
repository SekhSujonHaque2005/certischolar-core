from django.conf import settings
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET

from certischolar.api import APIError, page, text_value

from .models import ScholarshipScheme


@require_GET
def list_schemes(request):
    qs = public_schemes().order_by("deadline", "title", "id")
    open_only = text_value(request.GET, "open_only", 5).lower() or "true"
    if open_only not in {"true", "false"}:
        raise APIError(400, "open_only must be true or false.")
    if open_only == "true":
        qs = qs.filter(deadline__gte=timezone.localdate())
    if category := text_value(request.GET, "category", 100):
        qs = qs.filter(category__icontains=category)
    if query := text_value(request.GET, "search", 150):
        qs = qs.filter(
            Q(title__icontains=query)
            | Q(code__icontains=query)
            | Q(publisher__icontains=query)
            | Q(description__icontains=query)
        )
    return page(request, qs, lambda scheme: scheme.to_dict())


@require_GET
def scheme_detail(request, code: str):
    scheme = get_object_or_404(public_schemes(), code=code)
    return JsonResponse(scheme.to_dict())


def public_schemes():
    rows = ScholarshipScheme.objects.filter(
        Q(institution__isnull=True) | Q(institution__active=True), is_active=True,
    ).select_related("sponsor_trust")
    return rows if settings.DEBUG else rows.exclude(institution__sandbox_only=True)
