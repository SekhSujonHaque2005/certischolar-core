"""Tenant configuration and immutable institutional operations."""

import uuid

from django.conf import settings
from django.db import models


class Institution(models.Model):
    id = models.SlugField(primary_key=True, max_length=64)
    name = models.CharField(max_length=160)
    active = models.BooleanField(default=True)
    sandbox_only = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [
            ("manage_staff", "Manage institutional staff invitations and access"),
            ("approve_scheme_changes", "Approve institutional scheme changes"),
            ("review_privacy_requests", "Review institutional privacy requests"),
            ("export_institution_audit", "Export institutional audit data"),
        ]


class Department(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey(Institution, on_delete=models.PROTECT)
    parent = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    code = models.SlugField(max_length=48)
    name = models.CharField(max_length=160)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["code", "id"]
        constraints = [models.UniqueConstraint(fields=["institution", "code"], name="cs_department_code_unique")]


class AcademicCycle(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey(Institution, on_delete=models.PROTECT)
    code = models.SlugField(max_length=32)
    starts_on = models.DateField()
    ends_on = models.DateField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-starts_on", "id"]
        constraints = [
            models.UniqueConstraint(fields=["institution", "code"], name="cs_cycle_code_unique"),
            models.CheckConstraint(condition=models.Q(ends_on__gte=models.F("starts_on")), name="cs_cycle_dates_in_order"),
        ]


class StaffInvitation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey(Institution, on_delete=models.PROTECT)
    email = models.EmailField()
    role = models.CharField(max_length=24)
    invite_code = models.CharField(max_length=24, blank=True, default="")
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [models.UniqueConstraint(
            fields=["institution", "email"], condition=models.Q(closed_at__isnull=True),
            name="cs_one_open_staff_invitation",
        )]


class InstitutionEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey(Institution, on_delete=models.PROTECT, related_name="+")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    kind = models.CharField(max_length=64)
    resource_id = models.CharField(max_length=64)
    reason = models.CharField(max_length=500, blank=True)
    details = models.JSONField(default=dict)
    request_id = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [models.Index(fields=["institution", "-created_at"], name="cs_inst_audit_time_idx")]


class SchemeChange(models.Model):
    class Status(models.TextChoices):
        PROPOSED = "PROPOSED", "Proposed"
        APPROVED = "APPROVED", "Approved for release"
        APPLIED = "APPLIED", "Applied"
        REJECTED = "REJECTED", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey(Institution, on_delete=models.PROTECT)
    target_code = models.SlugField(max_length=64)
    base_revision = models.DateTimeField(null=True)
    effective_on = models.DateField()
    definition = models.JSONField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PROPOSED)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [models.Index(fields=["institution", "status", "effective_on"], name="cs_scheme_change_due_idx")]


class PolicyCircular(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT"
        PUBLISHED = "PUBLISHED"
        SUPERSEDED = "SUPERSEDED"
        WITHDRAWN = "WITHDRAWN"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey(Institution, on_delete=models.PROTECT)
    scheme = models.ForeignKey("schemes.ScholarshipScheme", on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    reference = models.CharField(max_length=200)
    source_locale = models.CharField(max_length=5)
    clauses = models.JSONField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["scheme_id", "-version", "id"]
        permissions = [("approve_policy_content", "Approve policy circulars and reviewed translations")]
        constraints = [
            models.UniqueConstraint(fields=["scheme", "version"], name="cs_policy_circular_version_unique"),
            models.UniqueConstraint(fields=["scheme"], condition=models.Q(status="PUBLISHED"),
                                    name="cs_one_published_circular"),
        ]


class PolicyTranslation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    circular = models.ForeignKey(PolicyCircular, on_delete=models.PROTECT, related_name="translations")
    locale = models.CharField(max_length=5)
    paragraphs = models.JSONField()
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    approved_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["locale", "id"]
        constraints = [models.UniqueConstraint(fields=["circular", "locale"], name="cs_circular_translation_locale_unique")]


class StudentPreferences(models.Model):
    student = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True)
    locale = models.CharField(max_length=5, default="en")
    font_scale = models.PositiveSmallIntegerField(default=100)
    reduced_motion = models.BooleanField(default=False)
    reminders = models.BooleanField(default=False)
    personalization = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class SupportCase(models.Model):
    class Type(models.TextChoices):
        GUIDANCE = "GUIDANCE"
        APPOINTMENT = "APPOINTMENT"
        CORRECTION = "CORRECTION"
        ACCESS = "ACCESS"
        ERASURE = "ERASURE"
        GRIEVANCE = "GRIEVANCE"

    class Status(models.TextChoices):
        OPEN = "OPEN"
        IN_PROGRESS = "IN_PROGRESS"
        RESOLVED = "RESOLVED"
        DECLINED = "DECLINED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey(Institution, on_delete=models.PROTECT)
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="support_cases")
    kind = models.CharField(max_length=24, choices=Type.choices)
    message = models.CharField(max_length=2000)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    resolution = models.CharField(max_length=1000, blank=True)
    appointment_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "id"]
        permissions = [("answer_support_case", "Handle institutional student-support cases")]


class LegalHold(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey(Institution, on_delete=models.PROTECT)
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    released_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    reason = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)
    released_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "id"]
        permissions = [("manage_legal_hold", "Manage institutional legal holds")]
        constraints = [models.UniqueConstraint(fields=["institution", "student"], condition=models.Q(released_at__isnull=True),
                                               name="cs_one_active_student_hold")]
