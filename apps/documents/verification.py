"""Record human document inspection separately from issuer verification."""

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from certischolar.api import APIError, json_object, text_value

from .models import DocumentVerificationReview
from .views import APPLICATION_ROLES, require_reviewable_document, scoped_document
from .workflow import accessible_application, command, complete_command, etag, event, latest_document


def review_response(request, application, document, review, *, status=200, replayed=False):
    latest = latest_document(application, document.doc_type)
    data = {
        "documentId": str(document.id),
        "isCurrentVersion": latest is not None and latest.id == document.id,
        "manualReview": None,
    }
    if review:
        data["manualReview"] = {
            "id": str(review.id),
            "result": review.result,
            "recordedAt": review.recorded_at.isoformat(),
        }
        if request.portal_user.role != Role.STUDENT:
            data["manualReview"].update(
                rationale=review.rationale,
                reviewerId=str(review.reviewer_id) if review.reviewer_id else None,
                documentSha256=review.document_sha256,
            )
    headers = {"ETag": etag(application)}
    if replayed:
        headers["Idempotency-Replayed"] = "true"
    return JsonResponse(data, status=status, headers=headers)


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(*APPLICATION_ROLES)
def document_verification(request, document_id):
    if request.method == "POST" and request.portal_user.role != Role.REVIEWER:
        raise APIError(403, "Only the assigned reviewer can record a manual review.")
    document = scoped_document(request, document_id)
    if request.method == "GET":
        application = accessible_application(request, document.application_id)
        return review_response(request, application, document, document.verification_reviews.first())

    payload = json_object(request, allowed={"result", "rationale"})
    result = text_value(payload, "result", 16, required=True)
    rationale = text_value(payload, "rationale", 1000, required=True)
    if result not in DocumentVerificationReview.Result.values:
        raise APIError(400, "Choose CONSISTENT, DISCREPANCY, or INCONCLUSIVE for a manual review.")

    with transaction.atomic():
        application = accessible_application(request, document.application_id, lock=True)
        record = command(request, "manual-verification-review", {
            "document": str(document.id), "result": result, "rationale": rationale,
        })
        if record and record.resource_id:
            review = get_object_or_404(document.verification_reviews, pk=record.resource_id)
            return review_response(request, application, document, review, status=201, replayed=True)

        require_reviewable_document(request, application, document, require_version=True)
        review = document.verification_reviews.create(
            document_sha256=document.sha256_checksum, reviewer=request.portal_user,
            result=result, rationale=rationale,
        )
        application.save(update_fields=["updated_at"])
        event(request, application, "document.manual_review_recorded", document_id=str(document.id),
              review_id=str(review.id), result=result)
        complete_command(record, review.id)
        return review_response(request, application, document, review, status=201)
