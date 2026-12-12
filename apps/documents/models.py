"""Scholarship applications, uploaded verification documents, and OCR extracted fields."""
import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.dateparse import parse_datetime


class ApplicationStatus(models.TextChoices):
    DRAFT = "DRAFT", "Draft"
    SUBMITTED = "SUBMITTED", "Submitted"
    DOCUMENTS_PENDING = "DOCUMENTS_PENDING", "Documents Pending"
    PROCESSING = "PROCESSING", "Processing"
    UNDER_REVIEW = "UNDER_REVIEW", "Under Review"
    NEEDS_REUPLOAD = "NEEDS_REUPLOAD", "Needs Reupload"
    ELIGIBILITY_PENDING = "ELIGIBILITY_PENDING", "Eligibility Pending"
    COMMITTEE_REVIEW = "COMMITTEE_REVIEW", "Committee Review"
    FINAL_AWARDED = "FINAL_AWARDED", "Final Awarded"
    FINAL_NOT_AWARDED = "FINAL_NOT_AWARDED", "Final Not Awarded"
    DEFERRED = "DEFERRED", "Deferred"
    WITHDRAWN = "WITHDRAWN", "Withdrawn"


class DocumentType(models.TextChoices):
    MARKSHEET_10TH = "MARKSHEET_10TH", "10th Marksheet"
    MARKSHEET_12TH = "MARKSHEET_12TH", "12th Marksheet"
    INCOME_CERTIFICATE = "INCOME_CERTIFICATE", "Income Certificate"
    CASTE_CERTIFICATE = "CASTE_CERTIFICATE", "Caste Certificate"
    RESIDENCE_PROOF = "RESIDENCE_PROOF", "Residence Proof"
    DISABILITY_CERTIFICATE = "DISABILITY_CERTIFICATE", "Disability Certificate"
    ADMISSION_LETTER = "ADMISSION_LETTER", "Admission Letter"
    BONAFIDE_CERTIFICATE = "BONAFIDE_CERTIFICATE", "Bonafide Certificate"
    BANK_PASSBOOK = "BANK_PASSBOOK", "Bank Passbook"
    RECOMMENDATION_LETTER = "RECOMMENDATION_LETTER", "Recommendation Letter"
    OTHER_DOCUMENT = "OTHER_DOCUMENT", "Supporting Document"


def _generate_app_number() -> str:
    return f"CS-{timezone.now().year}-{secrets.token_hex(8).upper()}"


class Application(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application_number = models.CharField(max_length=32, unique=True, default=_generate_app_number)
    applicant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="applications"
    )
    scheme = models.ForeignKey(
        "schemes.ScholarshipScheme", on_delete=models.PROTECT, related_name="applications"
    )
    status = models.CharField(
        max_length=32, choices=ApplicationStatus.choices, default=ApplicationStatus.DRAFT, db_index=True
    )
    declared_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    declared_annual_income = models.PositiveIntegerField(null=True, blank=True)
    recomputed_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    rule_engine_result = models.CharField(max_length=32, default="PENDING")
    rule_engine_notes = models.JSONField(default=dict, blank=True)
    policy_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    committee_round = models.PositiveIntegerField(default=1, editable=False)
    assigned_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_reviews",
    )
    committee_members = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="assigned_committee_cases"
    )
    reviewer_remarks = models.TextField(blank=True)
    custom_responses = models.JSONField(default=dict, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "id"]
        indexes = [models.Index(fields=["status", "-updated_at"], name="cs_app_status_updated_idx")]
        constraints = [
            models.UniqueConstraint(fields=["applicant", "scheme"], name="uniq_applicant_scheme")
        ]

    def to_dict(self, include_documents: bool = False, *, include_internal: bool = True) -> dict:
        data = {
            "id": str(self.id),
            "applicationNumber": self.application_number,
            "applicantName": self.applicant.full_name,
            "applicantEmail": self.applicant.email,
            "applicantRegId": self.applicant.reg_id or "",
            "scheme": {
                "id": str(self.scheme.id),
                "code": self.scheme.code,
                "title": self.scheme.title,
                "benefit": self.scheme.benefit_summary,
                "academicCycle": self.scheme.academic_cycle,
                "requiredDocuments": self.scheme.required_documents if isinstance(self.scheme.required_documents, list) else [],
                "customSteps": self.scheme.custom_steps if isinstance(self.scheme.custom_steps, list) else [],
            },
            "status": self.status,
            "declaredPercentage": float(self.declared_percentage) if self.declared_percentage is not None else None,
            "declaredAnnualIncome": self.declared_annual_income,
            "recomputedPercentage": float(self.recomputed_percentage) if self.recomputed_percentage is not None else None,
            "ruleEngineResult": self.rule_engine_result,
            "ruleEngineNotes": self.rule_engine_notes,
            "customResponses": self.custom_responses if isinstance(self.custom_responses, dict) else {},
            "submittedAt": self.submitted_at.isoformat() if self.submitted_at else None,
            "updatedAt": self.updated_at.isoformat(),
        }
        if include_internal:
            data["reviewerRemarks"] = self.reviewer_remarks
        if include_documents:
            data["documents"] = [doc.to_dict(include_internal=include_internal) for doc in self.documents.all()]
        return data

    def __str__(self) -> str:
        return f"{self.application_number} ({self.applicant.email} -> {self.scheme.code})"


class Document(models.Model):
    class Storage(models.TextChoices):
        LEGACY = "legacy", "Untracked content"
        DATABASE = "database", "Database"
        S3 = "s3", "Private object storage"
        B2 = "b2", "Backblaze B2"

    class DocStatus(models.TextChoices):
        UPLOADED = "UPLOADED", "Uploaded"
        OCR_DONE = "OCR_DONE", "OCR Extracted"
        VERIFIED = "VERIFIED", "Verified"
        REJECTED = "REJECTED", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="documents")
    doc_type = models.CharField(max_length=32, choices=DocumentType.choices)
    custom_label = models.CharField(max_length=120, blank=True)
    file_name = models.CharField(max_length=255)
    file_size = models.PositiveIntegerField()
    mime_type = models.CharField(max_length=100, default="application/pdf")
    storage_key = models.CharField(max_length=500)
    storage_backend = models.CharField(max_length=12, choices=Storage.choices, default=Storage.LEGACY)
    storage_version = models.CharField(max_length=1024, blank=True)
    sha256_checksum = models.CharField(max_length=64)
    status = models.CharField(max_length=24, choices=DocStatus.choices, default=DocStatus.UPLOADED)
    raw_ocr_text = models.TextField(blank=True)
    aggregate_confidence = models.FloatField(default=0.0)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at", "id"]

    def to_dict(self, *, include_internal=True) -> dict:
        available = self.storage_backend != self.Storage.LEGACY
        data = {
            "id": str(self.id),
            "docType": self.doc_type,
            "customLabel": self.custom_label or None,
            "fileName": self.file_name,
            "fileSize": self.file_size,
            "mimeType": self.mime_type,
            "sha256": self.sha256_checksum,
            "status": self.status if available else "CONTENT_UNAVAILABLE",
            "aggregateConfidence": self.aggregate_confidence if available else 0,
            "uploadedAt": self.uploaded_at.isoformat(),
            "extractedFields": [f.to_dict(include_rationale=include_internal) for f in self.extracted_fields.all()] if available else [],
        }
        if include_internal and available:
            data["rawOcrText"] = self.raw_ocr_text
            try:
                ocr_row = self.ocr
            except DocumentOCR.DoesNotExist:
                ocr_row = None
            if ocr_row and isinstance(ocr_row.credential_check, dict):
                if img_ver := ocr_row.credential_check.get("imageVerification"):
                    data["imageVerification"] = img_ver
        return data

    def __str__(self) -> str:
        return f"{self.application.application_number} - {self.doc_type}"


class ExtractedField(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="extracted_fields")
    field_name = models.CharField(max_length=80)
    extracted_value = models.CharField(max_length=255, blank=True)
    confidence = models.FloatField(default=0.0)
    corrected_value = models.CharField(max_length=255, blank=True)
    is_corrected = models.BooleanField(default=False)
    corrected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    correction_rationale = models.TextField(blank=True)
    box_ymin = models.FloatField(null=True, blank=True)
    box_xmin = models.FloatField(null=True, blank=True)
    box_ymax = models.FloatField(null=True, blank=True)
    box_xmax = models.FloatField(null=True, blank=True)
    page_number = models.PositiveSmallIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["page_number", "field_name"]

    def to_dict(self, *, include_rationale=True) -> dict:
        box = None
        if None not in (self.box_ymin, self.box_xmin, self.box_ymax, self.box_xmax):
            box = {"ymin": self.box_ymin, "xmin": self.box_xmin, "ymax": self.box_ymax, "xmax": self.box_xmax}
        data = {
            "id": str(self.id),
            "fieldName": self.field_name,
            "extractedValue": self.extracted_value,
            "confidence": self.confidence,
            "correctedValue": self.corrected_value if self.is_corrected else None,
            "isCorrected": self.is_corrected,
            "boundingBox": box,
            "pageNumber": self.page_number,
        }
        if include_rationale:
            data["correctionRationale"] = self.correction_rationale
        return data

    def __str__(self) -> str:
        val = self.corrected_value if self.is_corrected else self.extracted_value
        return f"{self.field_name}: {val}"


class DocumentContent(models.Model):
    document = models.OneToOneField(Document, on_delete=models.CASCADE, primary_key=True)
    content = models.BinaryField(editable=False)


class DocumentUploadSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="upload_sessions")
    doc_type = models.CharField(max_length=32, choices=DocumentType.choices)
    file_name = models.CharField(max_length=200)
    mime_type = models.CharField(max_length=100)
    sha256_checksum = models.CharField(max_length=64)
    expected_size = models.PositiveIntegerField()
    received_size = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)
    document = models.ForeignKey(Document, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["application", "expires_at"], name="cs_upload_app_expiry_idx")]


class DocumentUploadChunk(models.Model):
    upload = models.ForeignKey(DocumentUploadSession, on_delete=models.CASCADE, related_name="chunks")
    offset = models.PositiveIntegerField()
    sha256_checksum = models.CharField(max_length=64)
    content = models.BinaryField(editable=False)

    class Meta:
        ordering = ["offset"]
        constraints = [models.UniqueConstraint(fields=["upload", "offset"], name="cs_upload_chunk_offset_unique")]


class DocumentOCR(models.Model):
    class State(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
        PROCESSING = "PROCESSING", "Processing"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        REVIEW_REQUIRED = "REVIEW_REQUIRED", "Needs human review"
        FAILED = "FAILED", "Failed"
        SUPERSEDED = "SUPERSEDED", "Superseded"

    document = models.OneToOneField(Document, on_delete=models.CASCADE, primary_key=True, related_name="ocr")
    state = models.CharField(max_length=20, choices=State.choices, default=State.QUEUED)
    request_id = models.CharField(max_length=32, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)
    lease = models.UUIDField(null=True, editable=False)
    lease_expires_at = models.DateTimeField(null=True, editable=False)
    reason = models.CharField(max_length=40, blank=True)
    pages = models.JSONField(default=list, blank=True)
    credential_check = models.JSONField(default=dict, blank=True)
    profile_snapshot = models.JSONField(default=dict, blank=True)
    classification = models.JSONField(default=dict, blank=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [
            models.Index(fields=["state", "available_at"], name="cs_ocr_available_idx"),
            models.Index(fields=["state", "lease_expires_at"], name="cs_ocr_lease_idx"),
        ]

    def credential_result(self, *, include_internal):
        if not self.credential_check:
            return None
        evidence = self.credential_check.copy()
        if evidence["status"] == "SIGNATURE_VALID":
            valid_until = parse_datetime(evidence.get("validUntil", ""))
            if valid_until is None or timezone.is_naive(valid_until) or valid_until <= timezone.now():
                evidence.update(status="REVIEW_REQUIRED", reason="SIGNATURE_EVIDENCE_EXPIRED")
        if not include_internal:
            evidence.pop("signerFingerprint", None)
        return evidence


class DocumentOCRRevision(models.Model):
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="ocr_revisions")
    state = models.CharField(max_length=20, choices=DocumentOCR.State.choices)
    reason = models.CharField(max_length=40, blank=True)
    pages = models.JSONField(default=list)
    credential_check = models.JSONField(default=dict)
    profile_snapshot = models.JSONField(default=dict)
    classification = models.JSONField(default=dict)
    request_id = models.CharField(max_length=32, blank=True)
    attempts = models.PositiveSmallIntegerField()
    finished_at = models.DateTimeField(null=True)
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-archived_at", "-id"]


class DocumentVerificationReview(models.Model):
    class Result(models.TextChoices):
        CONSISTENT = "CONSISTENT", "Consistent on inspection"
        DISCREPANCY = "DISCREPANCY", "Discrepancy found"
        INCONCLUSIVE = "INCONCLUSIVE", "Inconclusive"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="verification_reviews")
    document_sha256 = models.CharField(max_length=64, editable=False)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    result = models.CharField(max_length=16, choices=Result.choices)
    rationale = models.CharField(max_length=1000)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-recorded_at", "-id"]
        indexes = [models.Index(fields=["document", "-recorded_at", "-id"], name="cs_doc_ver_review_idx")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(result__in=("CONSISTENT", "DISCREPANCY", "INCONCLUSIVE")),
                name="cs_doc_ver_review_result",
            ),
        ]


class DocumentSourceCheck(models.Model):
    class Outcome(models.TextChoices):
        PENDING = "PENDING", "Awaiting source check"
        MATCH = "MATCH_RECORDED", "Reviewer recorded a source match"
        MISMATCH = "MISMATCH_RECORDED", "Reviewer recorded a source mismatch"
        UNAVAILABLE = "SOURCE_UNAVAILABLE", "Source unavailable or unsupported"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="source_checks")
    document_sha256 = models.CharField(max_length=64, editable=False)
    source = models.CharField(max_length=32)
    consent_recorded_at = models.DateTimeField(auto_now_add=True)
    consent_expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True)
    outcome = models.CharField(max_length=24, choices=Outcome.choices, default=Outcome.PENDING)
    checked_at = models.DateTimeField(null=True)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    reference = models.CharField(max_length=120, blank=True)
    rationale = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ["-consent_recorded_at", "-id"]
        indexes = [models.Index(fields=["document", "source", "-consent_recorded_at"], name="cs_source_doc_date_idx")]


class SandboxVerification(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    consent = models.ForeignKey(DocumentSourceCheck, on_delete=models.CASCADE, related_name="sandbox_checks")
    state_hash = models.CharField(max_length=64)
    verifier = models.CharField(max_length=86, blank=True)
    challenge = models.CharField(max_length=43)
    code_hash = models.CharField(max_length=64, blank=True)
    fixture = models.CharField(max_length=24)
    outcome = models.CharField(max_length=24, blank=True)
    expires_at = models.DateTimeField(db_index=True)
    completed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]


class DocumentProfile(models.Model):
    class Kind(models.TextChoices):
        EXTRACTION = "EXTRACTION"
        GRADING = "GRADING"

    class Status(models.TextChoices):
        DRAFT = "DRAFT"
        TESTED = "TESTED"
        PUBLISHED = "PUBLISHED"
        SUPERSEDED = "SUPERSEDED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey("institutions.Institution", on_delete=models.PROTECT)
    doc_type = models.CharField(max_length=32, choices=DocumentType.choices)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    version = models.PositiveIntegerField()
    source_reference = models.CharField(max_length=200)
    definition = models.JSONField()
    tests = models.JSONField(default=list)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["kind", "doc_type", "-version", "pk"]
        permissions = [("publish_document_profile", "Publish reviewed document extraction and grading profiles")]
        constraints = [
            models.UniqueConstraint(fields=["institution", "doc_type", "kind", "version"], name="cs_doc_profile_version_unique"),
            models.UniqueConstraint(fields=["institution", "doc_type", "kind"], condition=models.Q(status="PUBLISHED"),
                                    name="cs_doc_profile_one_published"),
        ]


class ReviewEscalation(models.Model):
    class Category(models.TextChoices):
        DOCUMENT_MISMATCH = "DOCUMENT_MISMATCH"
        OCR_QUALITY = "OCR_QUALITY"
        POLICY_AMBIGUITY = "POLICY_AMBIGUITY"
        SECURITY_CONCERN = "SECURITY_CONCERN"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(Application, on_delete=models.PROTECT, related_name="review_escalations")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    category = models.CharField(max_length=24, choices=Category.choices)
    explanation = models.CharField(max_length=1000)
    resolution = models.CharField(max_length=1000, blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    resolved_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        permissions = [("resolve_review_escalation", "Resolve escalated application review cases")]
        constraints = [models.UniqueConstraint(
            fields=["application"], condition=models.Q(resolved_at__isnull=True), name="cs_one_open_review_escalation",
        )]


class WorkflowEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(Application, on_delete=models.PROTECT, related_name="workflow_events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    event = models.CharField(max_length=64)
    details = models.JSONField(default=dict)
    request_id = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [models.Index(fields=["application", "-created_at"], name="cs_workflow_app_date_idx")]


class WorkflowCommand(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    operation = models.CharField(max_length=40)
    key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    resource_id = models.UUIDField(null=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["actor", "operation", "key"], name="cs_workflow_actor_op_key")]


class ApplicationMessage(models.Model):
    """Clarification and verification message thread scoped to a single application."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="application_messages")
    body = models.CharField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "applicationId": str(self.application_id),
            "senderId": str(self.sender_id),
            "senderName": self.sender.full_name,
            "senderRole": self.sender.role,
            "body": self.body,
            "createdAt": self.created_at.isoformat(),
        }
