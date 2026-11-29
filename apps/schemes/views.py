from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_GET

from .models import ScholarshipScheme


@require_GET
def list_schemes(request):
    qs = ScholarshipScheme.objects.select_related("sponsor_trust").all()
    if request.GET.get("open_only", "true").lower() != "false":
        qs = qs.filter(is_active=True)
    if category := (request.GET.get("category") or "").strip():
        qs = qs.filter(category__icontains=category)
    if query := (request.GET.get("search") or "").strip():
        qs = qs.filter(
            Q(title__icontains=query)
            | Q(code__icontains=query)
            | Q(publisher__icontains=query)
            | Q(description__icontains=query)
        )
    return JsonResponse({"results": [s.to_dict() for s in qs], "count": qs.count()})


@require_GET
def scheme_detail(request, code: str):
    scheme = get_object_or_404(ScholarshipScheme.objects.select_related("sponsor_trust"), code=code)
    return JsonResponse(scheme.to_dict())
