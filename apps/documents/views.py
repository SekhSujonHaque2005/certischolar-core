"""Tenant-scoped applications, private document intake, and reviewer decisions."""

from pathlib import PurePosixPath

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.evaluations.engine import evaluate_application
from apps.evaluations.models import EvaluationRecord, RankingRun
from apps.identity.authentication import require_roles, require_verified_onboarding
from apps.identity.models import Role, User
from apps.institutions.operations import tenant_schemes
from apps.schemes.models import ScholarshipScheme
from apps.schemes.validators import validate_custom_responses
from certischolar.api import APIError, json_object, page, text_value, uuid_value

from .models import (
    Application, ApplicationMessage, ApplicationStatus, Document, DocumentOCR, DocumentProfile, DocumentType,
    ExtractedField,
)
from .profile_rules import published_profile
from .scanning import scan_upload
from .storage import inspected_upload, read_document, store_document
from .workflow import (
    REVIEW_STATES, UPLOAD_STATES, accessible_application, application_response, capture_policy, command,
    complete_command, declared_values, enforce_version, etag, event, latest_document, notify_assigned_staff, notify_student,
    require_open_scheme, visible_applications,
)

APPLICATION_FIELDS = {"declared_percentage", "declared_annual_income"}
APPLICATION_ROLES = (Role.STUDENT, Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
MIN_COMMITTEE_MEMBERS = 2
MAX_DOCUMENTS_PER_APPLICATION = 30
MANUAL_FIELDS = {
    DocumentType.MARKSHEET_10TH: {"percentage", "marks_obtained", "max_marks", "grade_points"},
    DocumentType.MARKSHEET_12TH: {"percentage", "marks_obtained", "max_marks", "grade_points"},
    DocumentType.INCOME_CERTIFICATE: {"annual_income"},
    DocumentType.CASTE_CERTIFICATE: {"category_code"},
    DocumentType.RESIDENCE_PROOF: {"document_reference"},
    DocumentType.DISABILITY_CERTIFICATE: {"document_reference"},
    DocumentType.ADMISSION_LETTER: {"institution_name", "roll_number"},
    DocumentType.BONAFIDE_CERTIFICATE: {"institution_name", "roll_number"},
    DocumentType.BANK_PASSBOOK: {"bank_name", "ifsc_code"},
    DocumentType.RECOMMENDATION_LETTER: {"recommender_name"},
    DocumentType.OTHER_DOCUMENT: {"document_reference", "notes"},
}


def _check_required_documents(app):
    req_docs = app.scheme.required_documents if isinstance(app.scheme.required_documents, list) else []
    min_count = app.scheme.min_documents_required
    if not req_docs and not min_count:
        return
    uploaded = list(
        app.documents.exclude(storage_backend=Document.Storage.LEGACY).values("doc_type", "custom_label")
    )
    missing = []
    for item in req_docs:
        if not item.get("required"):
            continue
        dtype = item.get("docType")
        lbl = (item.get("label") or "").strip().lower()
        matched = any(
            doc["doc_type"] == dtype and (
                dtype != DocumentType.OTHER_DOCUMENT
                or not lbl
                or (doc["custom_label"] or "").strip().lower() == lbl
            )
            for doc in uploaded
        )
        if not matched:
            missing.append(item.get("label") or dtype)
    if missing:
        raise APIError(400, f"Upload required documents before submitting: {', '.join(missing)}.")
    if min_count and len(uploaded) < min_count:
        raise APIError(400, f"Upload at least {min_count} supporting documents before submitting ({len(uploaded)} uploaded).")


def filtered_applications(request, rows):
    state = text_value(request.GET, "status", 32).upper()
    if state and state not in ApplicationStatus.values:
        raise APIError(400, "status is not a valid application state.")
    return rows.filter(status=state) if state else rows


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(*APPLICATION_ROLES)
def applications_collection(request):
    user = request.portal_user
    if request.method == "GET":
        rows = filtered_applications(request, visible_applications(user, documents=True))
        return page(request, rows, lambda app: app.to_dict(include_documents=True, include_internal=user.role != Role.STUDENT))
    if user.role != Role.STUDENT:
        raise APIError(403, "Only students can create applications.")
    require_verified_onboarding(user, "Complete profile verification under Verification before applying for a scholarship.")

    data = json_object(request, allowed=APPLICATION_FIELDS | {"scheme_code", "submit", "custom_responses"})
    code = text_value(data, "scheme_code", 64, required=True)
    values = declared_values(data)
    submit = data.get("submit", False)
    if type(submit) is not bool:
        raise APIError(400, "submit must be a boolean.")
    scheme = get_object_or_404(ScholarshipScheme.objects.filter(tenant_schemes(user.tenant_id)), code=code)
    if "custom_responses" in data:
        values["custom_responses"] = validate_custom_responses(
            scheme.custom_steps, data.get("custom_responses"), require_fields=False,
        )
    with transaction.atomic():
        record = command(request, "create-application", data)
        if record and record.resource_id:
            app = accessible_application(request, record.resource_id)
            return application_response(request, app, status=201, replayed=True)
        require_open_scheme(scheme)
        try:
            with transaction.atomic():
                app = Application.objects.create(applicant=user, scheme=scheme, **values)
        except IntegrityError:
            if Application.objects.filter(applicant=user, scheme=scheme).exists():
                raise APIError(409, "An application already exists for this scheme.") from None
            raise
        event(request, app, "application.created")
        if submit:
            submit_locked(request, app)
        complete_command(record, app.id)
    response = application_response(request, app, status=201)
    response["Location"] = f"/api/v1/applications/{app.id}/"
    return response


def submit_locked(request, app):
    if app.status != ApplicationStatus.DRAFT:
        raise APIError(409, "Only a draft application can be submitted.")
    require_verified_onboarding(app.applicant, "Complete onboarding identity verification before submitting a scholarship application.")
    app.scheme = ScholarshipScheme.objects.select_for_update().get(pk=app.scheme_id)
    require_open_scheme(app.scheme)
    validate_custom_responses(app.scheme.custom_steps, app.custom_responses, require_fields=True)
    _check_required_documents(app)
    app.policy_snapshot = capture_policy(app.scheme, app.applicant.tenant_id)
    if settings.REQUIRE_APPROVED_SCHEME_POLICY and "governed_policy" not in app.policy_snapshot:
        raise APIError(409, "An approved institutional policy is required for new submissions.")
    if "governed_policy" in app.policy_snapshot and RankingRun.objects.filter(policy_id=app.policy_snapshot["version"]).exists():
        raise APIError(409, "This scheme cohort has already been ranked.")
    app.status = ApplicationStatus.SUBMITTED
    app.submitted_at = timezone.now()
    app.save(update_fields=["status", "submitted_at", "policy_snapshot", "updated_at"])
    evaluate_application(app, actor=request.portal_user, trigger=EvaluationRecord.Trigger.SUBMISSION)
    event(request, app, "application.submitted", policy_version=app.policy_snapshot["version"])
    notify_student(app, "application_submitted")


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_roles(*APPLICATION_ROLES)
def application_detail(request, application_id):
    if request.method == "PATCH":
        if request.portal_user.role != Role.STUDENT:
            raise APIError(403, "Only the student can edit a draft.")
        require_verified_onboarding(request.portal_user, "Complete onboarding verification before editing an application.")
        raw = json_object(request, allowed=APPLICATION_FIELDS | {"custom_responses"})
        data = declared_values(raw)
        with transaction.atomic():
            app = accessible_application(request, application_id, lock=True)
            enforce_version(request, app, required=True)
            if app.status != ApplicationStatus.DRAFT:
                raise APIError(409, "Only drafts can be edited.")
            if "custom_responses" in raw:
                merged = {**(app.custom_responses if isinstance(app.custom_responses, dict) else {}), **(raw.get("custom_responses") or {})}
                data["custom_responses"] = validate_custom_responses(app.scheme.custom_steps, merged, require_fields=False)
            if data:
                for field, value in data.items():
                    setattr(app, field, value)
                app.save(update_fields=[*data, "updated_at"])
                event(request, app, "application.draft_updated", fields=sorted(data))
        return application_response(request, app)

    app = accessible_application(request, application_id, documents=True)
    internal = request.portal_user.role != Role.STUDENT
    data = app.to_dict(include_documents=True, include_internal=internal)
    data["evaluations"] = [
        {
            "id": str(item.id), "trigger": item.trigger,
            "recomputedPercentage": float(item.recomputed_percentage) if item.recomputed_percentage is not None else None,
            "reviewedAnnualIncome": item.verified_annual_income,
            "result": item.result, "checks": item.checks_json.get("checks", []),
            "createdAt": item.created_at.isoformat(),
        }
        for item in app.evaluations.all()[:10]
    ]
    return JsonResponse(data, headers={"ETag": etag(app)})


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def submit_application(request, application_id):
    json_object(request, allowed=(), empty=True)
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        record = command(request, "submit-application", {"id": str(application_id)})
        if record and record.resource_id:
            return application_response(request, app, replayed=True)
        enforce_version(request, app, required=True)
        submit_locked(request, app)
        complete_command(record, app.id)
    return application_response(request, app)


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def withdraw_application(request, application_id):
    payload = json_object(request, allowed={"reason"}, empty=True)
    reason = text_value(payload, "reason", 1000)
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        record = command(request, "withdraw-application", {"id": str(application_id), "reason": reason})
        if record and record.resource_id:
            return application_response(request, app, replayed=True)
        enforce_version(request, app, required=True)
        if app.status not in REVIEW_STATES | {ApplicationStatus.DRAFT}:
            raise APIError(409, "This application cannot be withdrawn in its current state.")
        app.status = ApplicationStatus.WITHDRAWN
        app.save(update_fields=["status", "updated_at"])
        event(request, app, "application.withdrawn", reason=reason)
        complete_command(record, app.id)
    return application_response(request, app)


@csrf_exempt
@require_http_methods(["PUT"])
@require_roles(Role.ADMIN)
def assign_application(request, application_id):
    payload = json_object(request, allowed={"reviewer_id", "committee_member_ids"})
    reviewer_id = uuid_value(payload.get("reviewer_id"), "reviewer_id")
    ids = payload.get("committee_member_ids")
    if not isinstance(ids, list) or not MIN_COMMITTEE_MEMBERS <= len(ids) <= 20:
        raise APIError(400, "Provide between 2 and 20 committee member IDs.")
    ids = {uuid_value(item, "committee_member_ids") for item in ids}
    if len(ids) < MIN_COMMITTEE_MEMBERS:
        raise APIError(400, "At least two distinct committee members are required.")
    user = request.portal_user
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        enforce_version(request, app, required=True)
        if app.status not in REVIEW_STATES:
            raise APIError(409, "Assignments can only be changed before committee review.")
        quorum = app.policy_snapshot.get("governed_policy", {}).get("quorum", MIN_COMMITTEE_MEMBERS)
        if len(ids) < quorum:
            raise APIError(400, f"Assign at least {quorum} committee members for this scheme policy.")
        staff = User.objects.filter(tenant_id=user.tenant_id, is_active=True)
        reviewer = staff.filter(pk=reviewer_id, role=Role.REVIEWER).first()
        members = list(staff.filter(pk__in=ids, role=Role.COMMITTEE))
        if reviewer is None or len(members) != len(ids):
            raise APIError(400, "All assignees must be active staff in this institution with the required roles.")
        previous_reviewer = app.assigned_reviewer_id
        app.assigned_reviewer = reviewer
        adopt_policy = not app.policy_snapshot
        if adopt_policy:
            scheme = ScholarshipScheme.objects.select_for_update().get(pk=app.scheme_id)
            app.policy_snapshot = capture_policy(scheme)
            event(request, app, "application.policy_snapshotted", policy_version=app.policy_snapshot["version"])
        app.save(update_fields=["assigned_reviewer", "policy_snapshot", "updated_at"])
        if adopt_policy:
            evaluate_application(app, actor=user, trigger=EvaluationRecord.Trigger.MANUAL)
        app.committee_members.set(members)
        event(request, app, "application.staff_assigned", reviewer_id=str(reviewer_id), committee_ids=sorted(map(str, ids)))
        if previous_reviewer != reviewer.pk:
            notify_assigned_staff(app, reviewer, "reviewer_assigned")
    return application_response(request, app)


@require_GET
@require_roles(Role.ADMIN)
def application_audit(request, application_id):
    app = accessible_application(request, application_id)
    return page(request, app.workflow_events.all(), lambda record: {
        "id": str(record.id), "event": record.event, "actorId": str(record.actor_id) if record.actor_id else None,
        "requestId": record.request_id, "details": record.details, "createdAt": record.created_at.isoformat(),
    })


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT, Role.ADMIN)
def upload_document(request):
    if request.portal_user.role == Role.STUDENT:
        require_verified_onboarding(request.portal_user, "Complete profile verification before uploading scholarship documents.")
    if request.content_type != "multipart/form-data":
        raise APIError(415, "Content-Type must be multipart/form-data.")
    application_id = uuid_value(request.POST.get("application_id"), "application_id")
    doc_type = text_value(request.POST, "doc_type", 32) or text_value(request.POST, "document_type", 32)
    custom_label = text_value(request.POST, "custom_label", 120)
    uploaded = request.FILES.get("file")
    if doc_type not in DocumentType.values or not uploaded:
        raise APIError(400, "A supported doc_type and file are required.")
    accessible_application(request, application_id)
    data, mime_type, checksum = inspected_upload(uploaded)
    safe_name = PurePosixPath(uploaded.name.replace("\\", "/")).name[:200] or "document"

    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        record = command(request, "upload-document", {
            "application": str(application_id), "type": doc_type, "custom_label": custom_label, "sha256": checksum,
        })
        if record and record.resource_id:
            document = get_object_or_404(app.documents.exclude(storage_backend=Document.Storage.LEGACY), pk=record.resource_id)
            return uploaded_response(request, app, document, replayed=True)
        document, replayed = intake_document(request, app, doc_type, safe_name, data, mime_type, checksum, custom_label=custom_label)
        complete_command(record, document.id)
    return uploaded_response(request, app, document, replayed=replayed)


def intake_document(request, app, doc_type, safe_name, data, mime_type, checksum, *, custom_label: str = ""):
    # All upload entry points hold the application lock before intake.
    latest = latest_document(app, doc_type, custom_label=custom_label)
    if latest and latest.sha256_checksum == checksum:
        return latest, True
    enforce_version(request, app)
    if app.status not in UPLOAD_STATES:
        raise APIError(409, "Uploads are closed for this application.")
    if app.documents.exclude(storage_backend=Document.Storage.LEGACY).count() >= MAX_DOCUMENTS_PER_APPLICATION:
        raise APIError(409, "This application has reached its document version limit.")
    scan_upload(data)
    document = Document(
        application=app, doc_type=doc_type, custom_label=custom_label, file_name=safe_name, file_size=len(data), mime_type=mime_type,
        storage_key=f"documents/{app.id}/{doc_type}/{checksum}", sha256_checksum=checksum,
        status=Document.DocStatus.UPLOADED,
    )
    store_document(document, data)
    if settings.DOCUMENT_OCR_ENABLED:
        DocumentOCR.objects.create(
            document=document, request_id=request.request_id,
            profile_snapshot=published_profile(app.applicant.tenant_id, doc_type, DocumentProfile.Kind.EXTRACTION),
        )
    if app.status != ApplicationStatus.DRAFT:
        app.status = ApplicationStatus.UNDER_REVIEW
        app.save(update_fields=["status", "updated_at"])
        evaluate_application(app, actor=request.portal_user, trigger=EvaluationRecord.Trigger.DOCUMENT_UPLOAD)
    else:
        app.save(update_fields=["updated_at"])
    event(request, app, "document.uploaded", document_id=str(document.id), doc_type=doc_type)
    return document, False


def uploaded_response(request, app, document, *, replayed=False):
    url = f"/api/v1/documents/{document.id}/"
    headers = {"Location": url, "ETag": etag(app)}
    if replayed:
        headers["Idempotency-Replayed"] = "true"
    return JsonResponse({
        "document": document.to_dict(include_internal=request.portal_user.role != Role.STUDENT),
        "applicationStatus": app.status, "statusUrl": url,
    }, status=202, headers=headers)


def scoped_document(request, document_id):
    return get_object_or_404(
        Document.objects.filter(application__in=visible_applications(request.portal_user)),
        pk=document_id,
    )


@require_GET
@require_roles(*APPLICATION_ROLES)
def document_detail(request, document_id):
    document = scoped_document(request, document_id)
    internal = request.portal_user.role != Role.STUDENT
    data = document.to_dict(include_internal=internal)
    run = DocumentOCR.objects.filter(document=document).first()
    data["ocr"] = None if run is None else {"status": run.state, "reason": run.reason, "attempts": run.attempts}
    data["credentialVerification"] = run.credential_result(include_internal=internal) if run else None
    if run and internal:
        data["ocr"]["pages"] = run.pages
        if run.classification:
            data["ocr"]["classification"] = run.classification
        if run.profile_snapshot:
            data["ocr"]["profile"] = {
                key: run.profile_snapshot[key] for key in ("id", "version", "sourceReference")
            }
    return JsonResponse(data)


@require_GET
@require_roles(*APPLICATION_ROLES)
def document_content(request, document_id):
    document = scoped_document(request, document_id)
    data = read_document(document)
    event(request, document.application, "document.downloaded", document_id=str(document.id))
    return HttpResponse(data, content_type="application/octet-stream", headers={
        "Content-Disposition": content_disposition_header(True, document.file_name),
        "X-Document-Mime": document.mime_type,
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })


@require_GET
@require_roles(Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
def reviewer_queue(request):
    rows = visible_applications(request.portal_user).exclude(status=ApplicationStatus.DRAFT)
    return page(request, filtered_applications(request, rows), lambda app: app.to_dict())


@require_GET
@require_roles(Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
def reviewer_case_detail(request, application_id):
    return application_detail(request, application_id)


def reviewed_document(request, document_id):
    document = scoped_document(request, document_id)
    app = accessible_application(request, document.application_id, lock=True)
    require_reviewable_document(request, app, document)
    return app, document


def require_reviewable_document(request, app, document, *, require_version=False):
    enforce_version(request, app, required=require_version)
    if app.status not in REVIEW_STATES:
        raise APIError(409, "Evidence can only be changed during review.")
    latest = latest_document(app, document.doc_type)
    if latest is None or latest.id != document.id:
        raise APIError(409, "Only the latest available document version can be modified.")


@csrf_exempt
@require_POST
@require_roles(Role.REVIEWER)
def add_manual_field(request, document_id):
    require_verified_onboarding(request.portal_user, "Complete staff verification before modifying extracted fields.")
    payload = json_object(request, allowed={"field_name", "value", "rationale", "page_number"})
    name = text_value(payload, "field_name", 80, required=True)
    value = text_value(payload, "value", 255, required=True)
    rationale = text_value(payload, "rationale", 1000, required=True)
    page_number = payload.get("page_number", 1)
    if type(page_number) is not int or not 1 <= page_number <= 1000:
        raise APIError(400, "page_number must be an integer between 1 and 1000.")
    with transaction.atomic():
        app, document = reviewed_document(request, document_id)
        if name not in MANUAL_FIELDS[document.doc_type]:
            raise APIError(400, "This field is unsupported for the document type.")
        if document.extracted_fields.filter(field_name=name).exists():
            raise APIError(409, "This field already exists. Use the correction endpoint.")
        field = document.extracted_fields.create(
            field_name=name, page_number=page_number, corrected_value=value,
            is_corrected=True, corrected_by=request.portal_user, correction_rationale=rationale,
        )
        return record_evidence(request, app, field, "document.field_recorded", status=201)


@csrf_exempt
@require_POST
@require_roles(Role.REVIEWER)
def correct_extracted_field(request, field_id):
    require_verified_onboarding(request.portal_user, "Complete staff verification before correcting extracted fields.")
    payload = json_object(request, allowed={"corrected_value", "rationale"})
    value = text_value(payload, "corrected_value", 255, required=True)
    rationale = text_value(payload, "rationale", 1000, required=True)
    allowed = Document.objects.filter(application__in=visible_applications(request.portal_user))
    snapshot = get_object_or_404(ExtractedField.objects.filter(document__in=allowed), pk=field_id)
    with transaction.atomic():
        app, document = reviewed_document(request, snapshot.document_id)
        field = get_object_or_404(document.extracted_fields, pk=field_id)
        previous = field.corrected_value if field.is_corrected else field.extracted_value
        if field.is_corrected and previous == value and field.correction_rationale == rationale:
            return evidence_response(app, field)
        field.corrected_value = value
        field.is_corrected = True
        field.corrected_by = request.portal_user
        field.correction_rationale = rationale
        field.save(update_fields=["corrected_value", "is_corrected", "corrected_by", "correction_rationale", "updated_at"])
        return record_evidence(request, app, field, "document.field_corrected", previous=previous)


def record_evidence(request, app, field, name, *, previous=None, status=200):
    event(
        request, app, name, field_id=str(field.id), previous=previous,
        value=field.corrected_value, rationale=field.correction_rationale,
    )
    evaluate_application(app, actor=request.portal_user, trigger=EvaluationRecord.Trigger.FIELD_CORRECTION)
    return evidence_response(app, field, status=status)


def evidence_response(app, field, *, status=200):
    return JsonResponse({
        "field": field.to_dict(),
        "recomputedPercentage": float(app.recomputed_percentage) if app.recomputed_percentage is not None else None,
        "ruleEngineResult": app.rule_engine_result,
    }, status=status, headers={"ETag": etag(app)})


@csrf_exempt
@require_POST
@require_roles(Role.REVIEWER)
def reviewer_case_decision(request, application_id):
    require_verified_onboarding(request.portal_user, "Complete staff verification before recording verification decisions.")
    payload = json_object(request, allowed={"status", "remarks", "close_incomplete"})
    target = text_value(payload, "status", 32, required=True).upper()
    remarks = text_value(payload, "remarks", 1000, required=True)
    if target not in {ApplicationStatus.UNDER_REVIEW, ApplicationStatus.NEEDS_REUPLOAD, ApplicationStatus.COMMITTEE_REVIEW}:
        raise APIError(400, "Choose UNDER_REVIEW, NEEDS_REUPLOAD, or COMMITTEE_REVIEW.")
    close_incomplete = payload.get("close_incomplete", False)
    if type(close_incomplete) is not bool or (close_incomplete and target != ApplicationStatus.COMMITTEE_REVIEW):
        raise APIError(400, "close_incomplete is a boolean for a referral to committee only.")
    with transaction.atomic():
        app = accessible_application(request, application_id, lock=True)
        record = command(request, "reviewer-decision", {
            "id": str(application_id), "status": target, "remarks": remarks,
            **({"close_incomplete": True} if close_incomplete else {}),
        })
        if record and record.resource_id:
            return application_response(request, app, replayed=True)
        if app.status == target and app.reviewer_remarks == remarks:
            complete_command(record, app.id)
            return application_response(request, app)
        enforce_version(request, app)
        if app.status not in REVIEW_STATES:
            raise APIError(409, "This application is outside the review window.")
        quorum = app.policy_snapshot.get("governed_policy", {}).get("quorum", MIN_COMMITTEE_MEMBERS)
        completed = app.rule_engine_result in {"ELIGIBLE", "INELIGIBLE"}
        refer_incomplete = (
            close_incomplete and "governed_policy" in app.policy_snapshot
            and app.rule_engine_result == "REVIEW_REQUIRED" and app.scheme.deadline < timezone.localdate()
        )
        if close_incomplete and not refer_incomplete:
            raise APIError(409, "Closing incomplete evidence requires a governed case after the submission deadline.")
        ready_states = {ApplicationStatus.UNDER_REVIEW, ApplicationStatus.ELIGIBILITY_PENDING}
        if refer_incomplete:
            ready_states |= {ApplicationStatus.NEEDS_REUPLOAD, ApplicationStatus.DOCUMENTS_PENDING, ApplicationStatus.SUBMITTED}
        if target == ApplicationStatus.COMMITTEE_REVIEW and (
            app.status not in ready_states
            or not app.policy_snapshot
            or not (completed or refer_incomplete)
            or app.review_escalations.filter(resolved_at__isnull=True).exists()
            or app.committee_members.filter(is_active=True, role=Role.COMMITTEE, tenant_id=app.applicant.tenant_id).count() < quorum
        ):
            raise APIError(409, f"Committee review requires completed triage, resolved escalations and {quorum} active assigned members.")
        previous = app.status
        app.status = target
        app.reviewer_remarks = remarks
        app.save(update_fields=["status", "reviewer_remarks", "updated_at"])
        event(
            request, app, "application.review_decided", previous=previous,
            status=target, reason=remarks, incomplete_evidence=refer_incomplete,
        )
        if target == ApplicationStatus.NEEDS_REUPLOAD and previous != target:
            notify_student(app, "needs_reupload")
        elif target == ApplicationStatus.COMMITTEE_REVIEW and previous != target:
            members = app.committee_members.filter(is_active=True, role=Role.COMMITTEE, tenant_id=app.applicant.tenant_id)
            for member in members:
                notify_assigned_staff(app, member, "committee_assigned")
        complete_command(record, app.id)
    return application_response(request, app)


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(*APPLICATION_ROLES)
def application_messages(request, application_id):
    app = accessible_application(request, application_id)
    if request.method == "GET":
        return page(request, ApplicationMessage.objects.filter(application=app).select_related("sender"), lambda m: m.to_dict())
    data = json_object(request, allowed={"body"})
    body = text_value(data, "body", 2000, required=True)
    msg = ApplicationMessage.objects.create(application=app, sender=request.portal_user, body=body)
    event(request, app, "application.message_posted", message_id=str(msg.id))
    if request.portal_user.role == Role.REVIEWER and app.applicant_id != request.portal_user.pk:
        notify_student(app, "needs_reupload")
    return JsonResponse(msg.to_dict(), status=201)


@require_GET
@require_roles(*APPLICATION_ROLES)
def document_vault(request):
    user = request.portal_user
    docs = (
        Document.objects.filter(application__applicant=user, application__applicant__tenant_id=user.tenant_id)
        .exclude(storage_backend=Document.Storage.LEGACY)
        .select_related("application__scheme")
        .prefetch_related("extracted_fields")
        .order_by("-uploaded_at", "id")
    )
    seen_sha = set()
    rows = []
    for doc in docs:
        if doc.sha256_checksum in seen_sha:
            continue
        seen_sha.add(doc.sha256_checksum)
        item = doc.to_dict(include_internal=False)
        item["schemeCode"] = doc.application.scheme.code
        item["schemeTitle"] = doc.application.scheme.title
        item["applicationId"] = str(doc.application_id)
        item["applicationNumber"] = doc.application.application_number
        rows.append(item)
        if len(rows) >= 50:
            break
    return JsonResponse({"results": rows, "count": len(rows)})
