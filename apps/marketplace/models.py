"""CSR donor trusts and scholarship funding pledge models."""
import uuid

from django.conf import settings
from django.db import models


class DonorTrust(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=160, unique=True)
    slug = models.SlugField(max_length=80, unique=True)
    contact_email = models.EmailField()
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="managed_trusts",
    )
    focus_area = models.CharField(max_length=140, blank=True)
    budget_inr = models.PositiveBigIntegerField(default=0)
    disbursed_inr = models.PositiveBigIntegerField(default=0)
    is_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Donor Trust"
        verbose_name_plural = "Donor Trusts"

    def __str__(self) -> str:
        return self.name


class GrantPledge(models.Model):
    class PledgeStatus(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        PAUSED = "PAUSED", "Paused"
        COMPLETED = "COMPLETED", "Completed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    trust = models.ForeignKey(DonorTrust, on_delete=models.CASCADE, related_name="pledges")
    scheme_code = models.SlugField(max_length=64)
    academic_cycle = models.CharField(max_length=32, default="2026-27")
    committed_amount_inr = models.PositiveBigIntegerField()
    beneficiary_cap = models.PositiveIntegerField(default=50)
    status = models.CharField(max_length=24, choices=PledgeStatus.choices, default=PledgeStatus.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.trust.name} -> {self.scheme_code} ({self.academic_cycle})"


class PublisherAgency(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT"
        PENDING = "PENDING"
        NEEDS_CHANGES = "NEEDS_CHANGES"
        VERIFIED = "VERIFIED"
        REJECTED = "REJECTED"
        SUSPENDED = "SUSPENDED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey("institutions.Institution", on_delete=models.PROTECT)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="publisher_agencies")
    name = models.CharField(max_length=160)
    registration_id = models.CharField(max_length=80)
    website = models.URLField(max_length=500)
    contact_email = models.EmailField()
    office_address = models.CharField(max_length=500)
    organisation_evidence = models.CharField(max_length=200)
    representative_evidence = models.CharField(max_length=200)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    expires_on = models.DateField(null=True)
    verified_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "pk"]
        permissions = [("verify_agency", "Verify agency organisation and representative authority")]
        constraints = [models.UniqueConstraint(
            fields=["institution", "registration_id"], name="cs_agency_registration_unique",
        )]


class Opportunity(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agency = models.ForeignKey(PublisherAgency, on_delete=models.PROTECT, related_name="opportunities")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]


class OpportunityVersion(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT"
        SUBMITTED = "SUBMITTED"
        NEEDS_CHANGES = "NEEDS_CHANGES"
        APPROVED = "APPROVED"
        PUBLISHED = "PUBLISHED"
        SUSPENDED = "SUSPENDED"
        SUPERSEDED = "SUPERSEDED"
        REJECTED = "REJECTED"
        WITHDRAWN = "WITHDRAWN"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    opportunity = models.ForeignKey(Opportunity, on_delete=models.PROTECT, related_name="versions")
    version = models.PositiveIntegerField(default=1)
    title = models.CharField(max_length=200)
    category = models.CharField(max_length=64)
    education_level = models.CharField(max_length=80)
    location = models.CharField(max_length=120)
    description = models.CharField(max_length=3000)
    benefit = models.CharField(max_length=200)
    application_url = models.URLField(max_length=500)
    deadline = models.DateField(db_index=True)
    minimum_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    maximum_income = models.PositiveIntegerField(null=True)
    authority_reference = models.CharField(max_length=200)
    image_url = models.CharField(max_length=500, blank=True)
    tags = models.JSONField(default=list, blank=True)
    quota_seats = models.PositiveIntegerField(null=True, blank=True)
    is_renewable = models.BooleanField(default=False)
    required_documents = models.JSONField(default=list, blank=True)
    selection_stages = models.JSONField(default=list, blank=True)
    target_audience = models.JSONField(default=list, blank=True)
    custom_steps = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    high_risk = models.BooleanField(default=False)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-version", "pk"]
        permissions = [("moderate_opportunity", "Moderate and publish agency opportunities")]
        constraints = [
            models.UniqueConstraint(fields=["opportunity", "version"], name="cs_opportunity_version_unique"),
            models.UniqueConstraint(
                fields=["opportunity"], condition=models.Q(status="PUBLISHED"), name="cs_one_published_opportunity",
            ),
        ]


class OpportunityShortlist(models.Model):
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    opportunity = models.ForeignKey(Opportunity, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["student", "opportunity"], name="cs_opportunity_shortlist_unique")]


class OpportunityComplaint(models.Model):
    class Status(models.TextChoices):
        OPEN = "OPEN"
        INVESTIGATING = "INVESTIGATING"
        RESOLVED = "RESOLVED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(OpportunityVersion, on_delete=models.PROTECT)
    reporter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    category = models.CharField(max_length=32)
    description = models.CharField(max_length=1000)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    resolution = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "pk"]
        constraints = [models.UniqueConstraint(fields=["version", "reporter"], name="cs_one_complaint_per_version_reporter")]


class ScholarshipSource(models.Model):
    class Status(models.TextChoices):
        PROPOSED = "PROPOSED"
        APPROVED = "APPROVED"
        SUSPENDED = "SUSPENDED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey("institutions.Institution", on_delete=models.PROTECT)
    name = models.CharField(max_length=160)
    source_url = models.URLField(max_length=500)
    kind = models.CharField(max_length=16)
    terms_reference = models.CharField(max_length=200)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PROPOSED)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    expires_on = models.DateField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]
        permissions = [("approve_source", "Approve institutional scholarship data sources")]
        constraints = [models.UniqueConstraint(fields=["institution", "source_url"], name="cs_inst_source_url_unique")]


class SourceSnapshot(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.ForeignKey(ScholarshipSource, on_delete=models.PROTECT, related_name="snapshots")
    checksum = models.CharField(max_length=64)
    payload = models.JSONField()
    changes = models.JSONField(default=dict)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class AgencyEvidence(models.Model):
    class Kind(models.TextChoices):
        ORGANISATION = "ORGANISATION"
        REPRESENTATIVE = "REPRESENTATIVE"
        LISTING = "LISTING"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agency = models.ForeignKey(PublisherAgency, on_delete=models.PROTECT, related_name="evidence")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    file_name = models.CharField(max_length=200)
    file_size = models.PositiveIntegerField()
    mime_type = models.CharField(max_length=100)
    sha256_checksum = models.CharField(max_length=64)
    storage_key = models.CharField(max_length=500)
    storage_backend = models.CharField(max_length=12)
    storage_version = models.CharField(max_length=1024, blank=True)
    local_content = models.BinaryField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [models.UniqueConstraint(
            fields=["agency", "kind", "sha256_checksum"], name="cs_unique_agency_evidence_bytes",
        )]
