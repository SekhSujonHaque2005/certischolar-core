"""Immutable academic recomputation and eligibility rule evaluation audit models."""
import uuid

from django.conf import settings
from django.db import models


class EvaluationRecord(models.Model):
    class Trigger(models.TextChoices):
        SUBMISSION = "SUBMISSION", "Application Submission"
        DOCUMENT_UPLOAD = "DOCUMENT_UPLOAD", "Document Uploaded"
        FIELD_CORRECTION = "FIELD_CORRECTION", "Reviewer Field Correction"
        MANUAL = "MANUAL", "Manual Re-evaluation"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(
        "documents.Application", on_delete=models.CASCADE, related_name="evaluations"
    )
    evaluated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    trigger = models.CharField(max_length=32, choices=Trigger.choices, default=Trigger.SUBMISSION)
    recomputed_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    verified_annual_income = models.PositiveIntegerField(null=True, blank=True)
    result = models.CharField(max_length=32)
    checks_json = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.application.application_number} -> {self.result} ({self.trigger})"
