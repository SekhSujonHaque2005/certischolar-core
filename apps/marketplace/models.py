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
    is_verified = models.BooleanField(default=True)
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
