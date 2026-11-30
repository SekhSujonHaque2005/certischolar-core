"""Explicit reviewer escalations for cases requiring institutional judgement."""

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.operations import require_permission
from certischolar.api import APIError, json_object, page, text_value

from .models import ReviewEscalation
from .workflow import REVIEW_STATES, accessible_application, enforce_version, etag, event


def escalation_data(row):
    return {
        "id": str(row.pk), "applicationId": str(row.application_id), "category": row.category,
        "explanation": row.explanation, "resolution": row.resolution or None, "createdAt": row.created_at.isoformat(),
        "resolvedAt": row.resolved_at.isoformat() if row.resolved_at else None,
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.REVIEWER, Role.ADMIN)
def application_escalations(request, application_id):
    if request.method == "GET":
        app = accessible_application(request, application_id)
        response = page(request, app.review_escalations.all(), escalation_data)
        response["ETag"] = etag(app)
        return response
    if request.portal_user.role != Role.REVIEWER:
        raise APIError(403, "The assigned reviewer opens the escalation.")
    body = json_object(request, allowed={"category", "explanation"})
    category = text_value(body, "category", 24, required=True)
    explanation = text_value(body, "explanation", 1000, required=True)
    if category not in ReviewEscalation.Category.values:
        raise APIError(400, "Choose a supported escalation category.")
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        current = app.review_escalations.filter(resolved_at__isnull=True).first()
        if current:
            if current.reviewer_id == request.portal_user.pk and (current.category, current.explanation) == (category, explanation):
                return JsonResponse(escalation_data(current), headers={"ETag": etag(app)})
            raise APIError(409, "This application already has an active escalation.")
        enforce_version(request, app, required=True)
        if app.status not in REVIEW_STATES:
            raise APIError(409, "This case is outside the review workflow.")
        row = app.review_escalations.create(reviewer=request.portal_user, category=category, explanation=explanation)
        app.save(update_fields=["updated_at"])
        event(request, app, "review.escalated", escalation_id=str(row.pk), category=category)
    return JsonResponse(escalation_data(row), status=201, headers={"ETag": etag(app)})


@require_GET
@require_roles(Role.ADMIN)
def escalation_queue(request):
    require_permission(request.portal_user, "documents.resolve_review_escalation")
    rows = ReviewEscalation.objects.filter(application__applicant__tenant_id=request.portal_user.tenant_id,
                                           resolved_at__isnull=True)
    return page(request, rows, escalation_data)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def resolve_escalation(request, application_id, escalation_id):
    require_permission(request.portal_user, "documents.resolve_review_escalation")
    body = json_object(request, allowed={"resolution"})
    resolution = text_value(body, "resolution", 1000, required=True)
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        row = get_object_or_404(app.review_escalations, pk=escalation_id)
        if row.reviewer_id == request.portal_user.pk:
            raise APIError(403, "An independent officer must resolve the escalation.")
        if row.resolved_at:
            if row.resolution == resolution and row.resolved_by_id == request.portal_user.pk:
                return JsonResponse(escalation_data(row), headers={"ETag": etag(app)})
            raise APIError(409, "The escalation already has a recorded resolution.")
        enforce_version(request, app, required=True)
        row.resolution, row.resolved_by, row.resolved_at = resolution, request.portal_user, timezone.now()
        row.save(update_fields=["resolution", "resolved_by", "resolved_at"])
        app.save(update_fields=["updated_at"])
        event(request, app, "review.escalation_resolved", escalation_id=str(row.pk), resolution=resolution)
    return JsonResponse(escalation_data(row), headers={"ETag": etag(app)})
