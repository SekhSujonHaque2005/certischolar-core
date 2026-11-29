"""Scholarship applications, uploaded verification documents, and OCR extracted fields."""
import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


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


class DocumentType(models.TextChoices):
    MARKSHEET_10TH = "MARKSHEET_10TH", "10th Marksheet"
    MARKSHEET_12TH = "MARKSHEET_12TH", "12th Marksheet"
    INCOME_CERTIFICATE = "INCOME_CERTIFICATE", "Income Certificate"
    CASTE_CERTIFICATE = "CASTE_CERTIFICATE", "Caste Certificate"
    RESIDENCE_PROOF = "RESIDENCE_PROOF", "Residence Proof"
    DISABILITY_CERTIFICATE = "DISABILITY_CERTIFICATE", "Disability Certificate"


def _generate_app_number() -> str:
    return f"CS-{timezone.now().year}-{secrets.token_hex(3).upper()}"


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
    assigned_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_reviews",
    )
    reviewer_remarks = models.TextField(blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(fields=["applicant", "scheme"], name="uniq_applicant_scheme")
        ]

    def to_dict(self, include_documents: bool = False) -> dict:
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
            },
            "status": self.status,
            "declaredPercentage": float(self.declared_percentage) if self.declared_percentage is not None else None,
            "declaredAnnualIncome": self.declared_annual_income,
            "recomputedPercentage": float(self.recomputed_percentage) if self.recomputed_percentage is not None else None,
            "ruleEngineResult": self.rule_engine_result,
            "ruleEngineNotes": self.rule_engine_notes,
            "reviewerRemarks": self.reviewer_remarks,
            "submittedAt": self.submitted_at.isoformat() if self.submitted_at else None,
            "updatedAt": self.updated_at.isoformat(),
        }
        if include_documents:
            data["documents"] = [doc.to_dict() for doc in self.documents.prefetch_related("extracted_fields").all()]
        return data

    def __str__(self) -> str:
        return f"{self.application_number} ({self.applicant.email} -> {self.scheme.code})"


class Document(models.Model):
    class DocStatus(models.TextChoices):
        UPLOADED = "UPLOADED", "Uploaded"
        OCR_DONE = "OCR_DONE", "OCR Extracted"
        VERIFIED = "VERIFIED", "Verified"
        REJECTED = "REJECTED", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="documents")
    doc_type = models.CharField(max_length=32, choices=DocumentType.choices)
    file_name = models.CharField(max_length=255)
    file_size = models.PositiveIntegerField()
    mime_type = models.CharField(max_length=100, default="application/pdf")
    storage_key = models.CharField(max_length=500)
    sha256_checksum = models.CharField(max_length=64)
    status = models.CharField(max_length=24, choices=DocStatus.choices, default=DocStatus.UPLOADED)
    raw_ocr_text = models.TextField(blank=True)
    aggregate_confidence = models.FloatField(default=0.0)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at"]

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "docType": self.doc_type,
            "fileName": self.file_name,
            "fileSize": self.file_size,
            "mimeType": self.mime_type,
            "sha256": self.sha256_checksum,
            "status": self.status,
            "rawOcrText": self.raw_ocr_text,
            "aggregateConfidence": self.aggregate_confidence,
            "uploadedAt": self.uploaded_at.isoformat(),
            "extractedFields": [f.to_dict() for f in self.extracted_fields.all()],
        }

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

    def to_dict(self) -> dict:
        box = None
        if None not in (self.box_ymin, self.box_xmin, self.box_ymax, self.box_xmax):
            box = {"ymin": self.box_ymin, "xmin": self.box_xmin, "ymax": self.box_ymax, "xmax": self.box_xmax}
        return {
            "id": str(self.id),
            "fieldName": self.field_name,
            "extractedValue": self.extracted_value,
            "confidence": self.confidence,
            "correctedValue": self.corrected_value if self.is_corrected else None,
            "isCorrected": self.is_corrected,
            "correctionRationale": self.correction_rationale,
            "boundingBox": box,
            "pageNumber": self.page_number,
        }

    def __str__(self) -> str:
        val = self.corrected_value if self.is_corrected else self.extracted_value
        return f"{self.field_name}: {val}"
