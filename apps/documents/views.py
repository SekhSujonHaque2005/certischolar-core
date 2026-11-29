"""Student application, document upload, and reviewer verification case views."""
import hashlib
import json
import uuid
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.evaluations.engine import evaluate_application
from apps.evaluations.models import EvaluationRecord
from apps.identity.authentication import enforce_tenant_access, require_roles, scope_tenant
from apps.identity.models import Role
from apps.notifications.models import EmailOutbox
from apps.notifications.publisher import queue_email_notification
from apps.schemes.models import ScholarshipScheme

from .models import Application, ApplicationStatus, Document, DocumentType, ExtractedField

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ALLOWED_MIME_TYPES = {"application/pdf", "image/png", "image/jpeg"}


def _seed_default_fields(document: Document) -> list[ExtractedField]:
    """Create structured verification fields for a newly accepted certificate."""
    defaults = {
        DocumentType.MARKSHEET_12TH: [
            ("board_name", "CBSE / Recognized Board", 0.85),
            ("marks_obtained", "", 0.0),
            ("max_marks", "500", 0.85),
            ("percentage", "", 0.0),
        ],
        DocumentType.MARKSHEET_10TH: [
            ("board_name", "Recognized Board", 0.85),
            ("percentage", "", 0.0),
        ],
        DocumentType.INCOME_CERTIFICATE: [
            ("annual_income", "", 0.0),
            ("issuing_authority", "Tehsildar / Revenue Officer", 0.82),
        ],
        DocumentType.CASTE_CERTIFICATE: [
            ("category_code", "", 0.0),
            ("issuing_authority", "District Magistrate / SDM", 0.82),
        ],
    }
    rows = defaults.get(document.doc_type, [("document_reference", document.file_name, 0.80)])
    return ExtractedField.objects.bulk_create(
        [
            ExtractedField(
                document=document,
                field_name=name,
                extracted_value=value,
                confidence=conf,
                page_number=1,
            )
            for name, value, conf in rows
        ]
    )


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT, Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
def applications_collection(request):
    user = request.portal_user
    if request.method == "GET":
        if user.role == Role.STUDENT:
            qs = Application.objects.filter(applicant=user).select_related("scheme")
        else:
            qs = scope_tenant(Application.objects.select_related("applicant", "scheme").all(), user)
            if status_filter := (request.GET.get("status") or "").strip():
                qs = qs.filter(status=status_filter)
        return JsonResponse({"results": [app.to_dict(include_documents=True) for app in qs]})

    if user.role not in {Role.STUDENT, Role.ADMIN}:
        return JsonResponse({"error": "Only enrolled students can create scholarship applications."}, status=403)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    scheme_code = (payload.get("scheme_code") or "").strip()
    if not scheme_code:
        return JsonResponse({"error": "scheme_code is required."}, status=400)
    scheme = get_object_or_404(ScholarshipScheme, code=scheme_code, is_active=True)

    declared_pct = None
    if payload.get("declared_percentage") not in (None, ""):
        try:
            declared_pct = Decimal(str(payload["declared_percentage"]))
        except (InvalidOperation, ValueError):
            return JsonResponse({"error": "declared_percentage must be numeric."}, status=400)

    declared_income = None
    if payload.get("declared_annual_income") not in (None, ""):
        try:
            declared_income = int(payload["declared_annual_income"])
        except (TypeError, ValueError):
            return JsonResponse({"error": "declared_annual_income must be an integer."}, status=400)

    submit_now = bool(payload.get("submit", False))
    try:
        with transaction.atomic():
            app = Application.objects.create(
                applicant=user,
                scheme=scheme,
                status=ApplicationStatus.SUBMITTED if submit_now else ApplicationStatus.DRAFT,
                declared_percentage=declared_pct,
                declared_annual_income=declared_income,
                submitted_at=timezone.now() if submit_now else None,
            )
            evaluate_application(app, actor=user, trigger=EvaluationRecord.Trigger.SUBMISSION)
            if submit_now:
                queue_email_notification(
                    to_email=user.email,
                    template_name="application_submitted",
                    recipient_name=user.full_name,
                    scheme_title=scheme.title,
                    app_number=app.application_number,
                    portal_url="https://student.certischolar.company",
                    priority=EmailOutbox.PRIORITY_HIGH,
                )
    except IntegrityError:
        return JsonResponse({"error": "You have already started an application for this scheme."}, status=409)

    return JsonResponse(app.to_dict(include_documents=True), status=201)


@require_GET
@require_roles(Role.STUDENT, Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
def application_detail(request, application_id):
    user = request.portal_user
    app = get_object_or_404(Application.objects.select_related("applicant", "scheme"), id=application_id)
    if denied := enforce_tenant_access(user, app.applicant.tenant_id):
        return denied
    if user.role == Role.STUDENT and app.applicant_id != user.id:
        return JsonResponse({"error": "Forbidden."}, status=403)
    data = app.to_dict(include_documents=True)
    data["evaluations"] = [
        {
            "id": str(ev.id),
            "trigger": ev.trigger,
            "recomputedPercentage": float(ev.recomputed_percentage) if ev.recomputed_percentage is not None else None,
            "verifiedAnnualIncome": ev.verified_annual_income,
            "result": ev.result,
            "checks": ev.checks_json.get("checks", []),
            "createdAt": ev.created_at.isoformat(),
        }
        for ev in app.evaluations.all()[:10]
    ]
    return JsonResponse(data)


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT, Role.ADMIN)
def upload_document(request):
    user = request.portal_user
    application_id = (request.POST.get("application_id") or "").strip()
    doc_type = (request.POST.get("doc_type") or request.POST.get("document_type") or "").strip()
    uploaded = request.FILES.get("file")

    if not application_id or not doc_type or not uploaded:
        return JsonResponse({"error": "application_id, doc_type, and file are required."}, status=400)
    if doc_type not in DocumentType.values:
        return JsonResponse({"error": "Unsupported document type."}, status=400)
    if uploaded.size > MAX_UPLOAD_BYTES:
        return JsonResponse({"error": "Uploaded file exceeds the 10 MB limit."}, status=400)

    mime_type = (uploaded.content_type or "application/octet-stream").lower()
    if mime_type not in ALLOWED_MIME_TYPES:
        return JsonResponse({"error": "Upload PDF, PNG, or JPEG documents only."}, status=400)

    app = get_object_or_404(Application.objects.select_related("applicant", "scheme"), id=application_id)
    if denied := enforce_tenant_access(request.portal_user, app.applicant.tenant_id):
        return denied
    if user.role == Role.STUDENT and app.applicant_id != user.id:
        return JsonResponse({"error": "Forbidden."}, status=403)

    raw_bytes = uploaded.read()
    checksum = hashlib.sha256(raw_bytes).hexdigest()
    safe_name = uploaded.name.replace("\\", "/").split("/")[-1][:200]
    storage_key = f"documents/{app.id}/{uuid.uuid4()}-{safe_name}"

    with transaction.atomic():
        doc = Document.objects.create(
            application=app,
            doc_type=doc_type,
            file_name=safe_name,
            file_size=len(raw_bytes),
            mime_type=mime_type,
            storage_key=storage_key,
            sha256_checksum=checksum,
            status=Document.DocStatus.OCR_DONE,
            aggregate_confidence=0.84,
        )
        _seed_default_fields(doc)
        if app.status in {
            ApplicationStatus.DRAFT,
            ApplicationStatus.SUBMITTED,
            ApplicationStatus.DOCUMENTS_PENDING,
            ApplicationStatus.NEEDS_REUPLOAD,
        }:
            app.status = ApplicationStatus.UNDER_REVIEW
            if not app.submitted_at:
                app.submitted_at = timezone.now()
            app.save(update_fields=["status", "submitted_at", "updated_at"])
        evaluate_application(app, actor=user, trigger=EvaluationRecord.Trigger.DOCUMENT_UPLOAD)

    return JsonResponse({"document": doc.to_dict(), "applicationStatus": app.status}, status=202)


@require_GET
@require_roles(Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
def reviewer_queue(request):
    qs = scope_tenant(
        Application.objects.exclude(status=ApplicationStatus.DRAFT).select_related("applicant", "scheme"),
        request.portal_user,
    )
    if status_filter := (request.GET.get("status") or "").strip():
        qs = qs.filter(status=status_filter)
    return JsonResponse({"results": [app.to_dict(include_documents=False) for app in qs]})


@require_GET
@require_roles(Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
def reviewer_case_detail(request, application_id):
    return application_detail(request, application_id)


@csrf_exempt
@require_POST
@require_roles(Role.REVIEWER, Role.ADMIN)
def correct_extracted_field(request, field_id):
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    corrected_value = str(payload.get("corrected_value", "")).strip()
    rationale = str(payload.get("rationale", "")).strip()
    if not corrected_value or not rationale:
        return JsonResponse({"error": "corrected_value and rationale are required."}, status=400)

    field = get_object_or_404(
        ExtractedField.objects.select_related("document__application__applicant", "document__application__scheme"), id=field_id
    )
    app = field.document.application
    if denied := enforce_tenant_access(request.portal_user, app.applicant.tenant_id):
        return denied

    with transaction.atomic():
        field.corrected_value = corrected_value
        field.is_corrected = True
        field.corrected_by = request.portal_user
        field.correction_rationale = rationale
        field.save(
            update_fields=["corrected_value", "is_corrected", "corrected_by", "correction_rationale", "updated_at"]
        )
        evaluation = evaluate_application(
            app, actor=request.portal_user, trigger=EvaluationRecord.Trigger.FIELD_CORRECTION
        )

    return JsonResponse(
        {
            "field": field.to_dict(),
            "recomputedPercentage": float(evaluation.recomputed_percentage) if evaluation.recomputed_percentage is not None else None,
            "ruleEngineResult": evaluation.result,
        }
    )


@csrf_exempt
@require_POST
@require_roles(Role.REVIEWER, Role.ADMIN)
def reviewer_case_decision(request, application_id):
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    next_status = (payload.get("status") or "").strip().upper()
    remarks = (payload.get("remarks") or "").strip()
    allowed = {
        ApplicationStatus.UNDER_REVIEW,
        ApplicationStatus.NEEDS_REUPLOAD,
        ApplicationStatus.COMMITTEE_REVIEW,
    }
    if next_status not in allowed:
        return JsonResponse({"error": "Reviewer decision must be UNDER_REVIEW, NEEDS_REUPLOAD, or COMMITTEE_REVIEW."}, status=400)

    app = get_object_or_404(Application.objects.select_related("applicant", "scheme"), id=application_id)
    if denied := enforce_tenant_access(request.portal_user, app.applicant.tenant_id):
        return denied
    app.status = next_status
    app.assigned_reviewer = request.portal_user
    if remarks:
        app.reviewer_remarks = remarks
    app.save(update_fields=["status", "assigned_reviewer", "reviewer_remarks", "updated_at"])
    if next_status == ApplicationStatus.NEEDS_REUPLOAD:
        queue_email_notification(
            to_email=app.applicant.email,
            template_name="needs_reupload",
            recipient_name=app.applicant.full_name,
            scheme_title=app.scheme.title,
            app_number=app.application_number,
            portal_url="https://student.certischolar.company",
            priority=EmailOutbox.PRIORITY_HIGH,
        )
    return JsonResponse(app.to_dict(include_documents=True))
