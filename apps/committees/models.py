"""Committee quorum voting and verified Scholar Passport award models."""
import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


def _generate_passport_code() -> str:
    return f"CS-PASS-{timezone.now().year}-{secrets.token_hex(8).upper()}"


class CommitteeVote(models.Model):
    class Decision(models.TextChoices):
        APPROVE = "APPROVE", "Approve Award"
        REJECT = "REJECT", "Reject"
        DEFER = "DEFER", "Defer"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(
        "documents.Application", on_delete=models.CASCADE, related_name="committee_votes"
    )
    voter = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="committee_votes"
    )
    decision = models.CharField(max_length=16, choices=Decision.choices)
    remarks = models.TextField(blank=True)
    round_number = models.PositiveIntegerField(default=1)
    override_basis = models.CharField(max_length=500, blank=True)
    voted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-voted_at"]
        constraints = [
            models.UniqueConstraint(fields=["application", "round_number", "voter"], name="uniq_committee_round_vote")
        ]

    def __str__(self) -> str:
        return f"{self.application.application_number}: {self.decision} by {self.voter.email}"


class ScholarPassport(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    passport_code = models.CharField(max_length=32, unique=True, default=_generate_passport_code)
    application = models.OneToOneField(
        "documents.Application", on_delete=models.CASCADE, related_name="scholar_passport"
    )
    awarded_benefit = models.CharField(max_length=160)
    academic_cycle = models.CharField(max_length=32)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_at"]

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "passportCode": self.passport_code,
            "applicationNumber": self.application.application_number,
            "scholarEmail": self.application.applicant.email,
            "scholarName": self.application.applicant.full_name,
            "schemeTitle": self.application.scheme.title,
            "awardedBenefit": self.awarded_benefit,
            "academicCycle": self.academic_cycle,
            "issuedAt": self.issued_at.isoformat(),
        }

    def __str__(self) -> str:
        return f"{self.passport_code} ({self.application.applicant.email})"


class ApplicationAppeal(models.Model):
    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        UPHELD = "UPHELD", "Decision upheld"
        REOPENED = "REOPENED", "Referred to a new panel"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.OneToOneField(
        "documents.Application", on_delete=models.PROTECT, related_name="appeal",
    )
    filed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    decision_event = models.ForeignKey("documents.WorkflowEvent", on_delete=models.PROTECT)
    reason = models.CharField(max_length=1000)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    resolution = models.CharField(max_length=1000, blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True)
    filed_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        permissions = [("resolve_application_appeal", "Can resolve an institutional scholarship appeal")]


class AwardOffer(models.Model):
    class Response(models.TextChoices):
        ACCEPTED = "ACCEPTED"
        DECLINED = "DECLINED"

    passport = models.OneToOneField(ScholarPassport, on_delete=models.PROTECT, related_name="offer")
    response = models.CharField(max_length=16, choices=Response.choices, blank=True)
    expires_on = models.DateField(null=True)
    responded_at = models.DateTimeField(null=True)

    class Meta:
        permissions = [("manage_award_lifecycle", "Manage institutional award lifecycle")]


class AwardRenewal(models.Model):
    class Status(models.TextChoices):
        SUBMITTED = "SUBMITTED"
        APPROVED = "APPROVED"
        REJECTED = "REJECTED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    passport = models.ForeignKey(ScholarPassport, on_delete=models.PROTECT, related_name="renewals")
    cycle = models.ForeignKey("institutions.AcademicCycle", on_delete=models.PROTECT)
    evidence = models.ForeignKey("documents.Document", on_delete=models.PROTECT)
    evidence_checksum = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SUBMITTED)
    reason = models.CharField(max_length=500, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [models.UniqueConstraint(fields=["passport", "cycle"], name="cs_award_renewal_once_per_cycle")]


class AwardMilestone(models.Model):
    class Kind(models.TextChoices):
        SCHEDULED = "SCHEDULED"
        RECORDED_DISBURSEMENT = "RECORDED_DISBURSEMENT"
        RECONCILED = "RECONCILED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    passport = models.ForeignKey(ScholarPassport, on_delete=models.PROTECT, related_name="milestones")
    kind = models.CharField(max_length=24, choices=Kind.choices)
    reference = models.CharField(max_length=120)
    effective_on = models.DateField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [models.UniqueConstraint(fields=["passport", "kind"], name="cs_award_milestone_kind_unique")]
