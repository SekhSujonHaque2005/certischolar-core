"""Committee quorum voting and verified Scholar Passport award models."""
import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


def _generate_passport_code() -> str:
    return f"CS-PASS-{timezone.now().year}-{secrets.token_hex(3).upper()}"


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
    voted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-voted_at"]
        constraints = [
            models.UniqueConstraint(fields=["application", "voter"], name="uniq_committee_vote_per_member")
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
