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
    input_snapshot = models.JSONField(default=dict, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.application.application_number} -> {self.result} ({self.trigger})"


class SchemePolicy(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        TESTED = "TESTED", "Tested"
        APPROVED = "APPROVED", "Approved"
        PUBLISHED = "PUBLISHED", "Published"
        SUPERSEDED = "SUPERSEDED", "Superseded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant_id = models.CharField(max_length=64)
    scheme = models.ForeignKey("schemes.ScholarshipScheme", on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    source_reference = models.CharField(max_length=500)
    definition = models.JSONField()
    scheme_snapshot = models.JSONField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True)
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True)
    approval_reason = models.CharField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-version"]
        permissions = [("approve_scheme_policy", "Can approve and publish institutional scheme policy")]
        constraints = [
            models.UniqueConstraint(fields=["tenant_id", "scheme", "version"], name="uniq_scheme_policy_version"),
            models.UniqueConstraint(
                fields=["tenant_id", "scheme"], condition=models.Q(status="PUBLISHED"),
                name="uniq_published_scheme_policy",
            ),
        ]


class PolicySimulation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    policy = models.ForeignKey(SchemePolicy, on_delete=models.PROTECT, related_name="simulations")
    executed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    baseline_policy = models.ForeignKey(SchemePolicy, on_delete=models.PROTECT, null=True, related_name="+")
    passed = models.BooleanField()
    results = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class RankingRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    policy = models.OneToOneField(SchemePolicy, on_delete=models.PROTECT, related_name="ranking_run")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    algorithm_version = models.CharField(max_length=32)
    summary = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


class RankingEntry(models.Model):
    class Allocation(models.TextChoices):
        PROVISIONAL = "PROVISIONAL", "Provisional seat"
        WAITLISTED = "WAITLISTED", "Waitlisted"
        INELIGIBLE = "INELIGIBLE", "Ineligible"
        EXCEPTION = "EXCEPTION", "Needs resolution"

    run = models.ForeignKey(RankingRun, on_delete=models.PROTECT, related_name="entries")
    evaluation = models.ForeignKey(EvaluationRecord, on_delete=models.PROTECT)
    application = models.ForeignKey("documents.Application", on_delete=models.PROTECT)
    rank = models.PositiveIntegerField(null=True)
    score = models.DecimalField(max_digits=9, decimal_places=6, null=True)
    bucket = models.CharField(max_length=64, blank=True)
    allocation = models.CharField(max_length=16, choices=Allocation.choices)
    evidence = models.JSONField()

    class Meta:
        ordering = ["rank", "application_id"]
        constraints = [
            models.UniqueConstraint(fields=["run", "application"], name="uniq_ranking_run_application"),
        ]
