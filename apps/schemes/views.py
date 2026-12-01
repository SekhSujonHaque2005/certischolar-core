from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from apps.identity.authentication import require_roles, resolve_portal_user
from apps.identity.models import Role, UserProfile
from certischolar.api import APIError, page, text_value

from .demo import demonstration_schemes
from .models import ScholarshipScheme, SchemeShortlist


@require_GET
def list_schemes(request):
    qs = listed_schemes(request).order_by("deadline", "title", "id")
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
    scheme = get_object_or_404(listed_schemes(request), code=code)
    return JsonResponse(scheme.to_dict())


def listed_schemes(request):
    include_demo = text_value(request.GET, "include_demo", 5).lower() or "true"
    if include_demo not in {"true", "false"}:
        raise APIError(400, "include_demo must be true or false.")
    rows = public_schemes()
    return rows.exclude(demonstration_schemes()) if include_demo == "false" else rows


def public_schemes():
    rows = ScholarshipScheme.objects.filter(
        Q(institution__isnull=True) | Q(institution__active=True), is_active=True,
    ).select_related("sponsor_trust")
    return rows if settings.DEBUG else rows.exclude(
        Q(institution__sandbox_only=True) | demonstration_schemes(),
    )


def _float_param(raw):
    if raw in (None, ""):
        return None
    try:
        return float(Decimal(str(raw)))
    except (InvalidOperation, ValueError):
        return None


@require_GET
def match_schemes(request):
    """Score open schemes against student profile defaults or explicit query parameters."""
    user = resolve_portal_user(request)
    pct = _float_param(request.GET.get("percentage"))
    income = _float_param(request.GET.get("income"))
    department = text_value(request.GET, "department", 120).lower()
    if user is not None:
        profile = UserProfile.objects.filter(user=user).first()
        if profile:
            if pct is None and profile.default_percentage is not None:
                pct = float(profile.default_percentage)
            if income is None and profile.default_annual_income is not None:
                income = float(profile.default_annual_income)
            if not department and profile.department:
                department = profile.department.lower()

    today = timezone.localdate()
    qs = listed_schemes(request).filter(deadline__gte=today).order_by("deadline", "title")
    results = []
    for scheme in qs:
        score = 62
        reasons = []
        gaps = []
        min_pct = float(scheme.min_percentage) if scheme.min_percentage is not None else None
        max_inc = scheme.max_annual_income

        if min_pct is not None:
            if pct is not None:
                if pct >= min_pct:
                    score += 22
                    reasons.append(f"Score {pct:.1f}% satisfies minimum {min_pct:.0f}%")
                else:
                    score -= min(38, int((min_pct - pct) * 2.5))
                    gaps.append(f"Requires {min_pct:.0f}%+ (profile has {pct:.1f}%)")
            else:
                gaps.append(f"Minimum {min_pct:.0f}% threshold")
        else:
            score += 12

        if max_inc is not None:
            if income is not None:
                if income <= max_inc:
                    score += 16
                    reasons.append(f"Income INR {int(income):,} within cap INR {max_inc:,}")
                else:
                    score -= 32
                    gaps.append(f"Income exceeds cap INR {max_inc:,}")
            else:
                gaps.append(f"Requires income cert under INR {max_inc:,}")
        else:
            score += 8

        if department and (department in scheme.category.lower() or department in scheme.description.lower()):
            score += 6
            reasons.append("Matches field of study")

        score = max(12, min(100, score))
        results.append({
            **scheme.to_dict(),
            "matchScore": score,
            "matchReasons": reasons,
            "eligibilityGaps": gaps,
        })

    results.sort(key=lambda item: (-item["matchScore"], item["deadline"]))
    return JsonResponse({"results": results, "count": len(results)})


@require_GET
@require_roles(Role.STUDENT)
def shortlist_collection(request):
    rows = (
        SchemeShortlist.objects.filter(user=request.portal_user, scheme__is_active=True)
        .select_related("scheme__sponsor_trust")
    )
    items = [{**row.scheme.to_dict(), "shortlistedAt": row.created_at.isoformat()} for row in rows]
    return JsonResponse({"results": items, "count": len(items)})


@csrf_exempt
@require_http_methods(["POST", "DELETE"])
@require_roles(Role.STUDENT)
def shortlist_item(request, code: str):
    scheme = get_object_or_404(public_schemes(), code=code)
    if request.method == "DELETE":
        SchemeShortlist.objects.filter(user=request.portal_user, scheme=scheme).delete()
        return JsonResponse({"shortlisted": False, "code": scheme.code})
    SchemeShortlist.objects.get_or_create(user=request.portal_user, scheme=scheme)
    return JsonResponse({"shortlisted": True, "code": scheme.code}, status=201)
