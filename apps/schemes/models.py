"""Institutional scholarship scheme catalog and eligibility threshold rules."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class ScholarshipScheme(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey("institutions.Institution", null=True, blank=True, on_delete=models.PROTECT)
    code = models.SlugField(max_length=64, unique=True)
    title = models.CharField(max_length=200)
    publisher = models.CharField(max_length=160)
    publisher_type = models.CharField(max_length=80, default="University")
    trust_label = models.CharField(max_length=120, default="Institutional listing")
    category = models.CharField(max_length=100, db_index=True)
    education_level = models.CharField(max_length=100, default="Undergraduate")
    location = models.CharField(max_length=120, default="Punjab, India")
    academic_cycle = models.CharField(max_length=32, default="2026-27")
    deadline = models.DateField()
    benefit_summary = models.CharField(max_length=160)
    benefit_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    min_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    max_annual_income = models.PositiveIntegerField(null=True, blank=True)
    requires_income_cert = models.BooleanField(default=False)
    requires_category_cert = models.BooleanField(default=False)
    quota_seats = models.PositiveIntegerField(default=250)
    tags = models.JSONField(default=list, blank=True)
    description = models.TextField()
    sponsor_trust = models.ForeignKey(
        "marketplace.DonorTrust",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="schemes",
    )
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["deadline", "title"]
        verbose_name = "Scholarship Scheme"
        verbose_name_plural = "Scholarship Schemes"

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "code": self.code,
            "title": self.title,
            "publisher": self.publisher,
            "publisherType": self.publisher_type,
            "trustLabel": self.trust_label,
            "category": self.category,
            "educationLevel": self.education_level,
            "location": self.location,
            "academicCycle": self.academic_cycle,
            "deadline": self.deadline.isoformat(),
            "isOpen": self.is_active and self.deadline >= timezone.localdate(),
            "benefit": self.benefit_summary,
            "benefitPercentage": float(self.benefit_percentage) if self.benefit_percentage is not None else None,
            "minPercentage": float(self.min_percentage) if self.min_percentage is not None else None,
            "maxAnnualIncome": self.max_annual_income,
            "requiresIncomeCert": self.requires_income_cert,
            "requiresCategoryCert": self.requires_category_cert,
            "quotaSeats": self.quota_seats,
            "tags": self.tags,
            "description": self.description,
            "sponsorTrust": self.sponsor_trust.name if self.sponsor_trust_id else None,
        }

    def __str__(self) -> str:
        return f"{self.title} ({self.code})"


class SchemeShortlist(models.Model):
    """Saved bookmark entries for institutional scholarship schemes."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="scheme_shortlist")
    scheme = models.ForeignKey(ScholarshipScheme, on_delete=models.CASCADE, related_name="shortlisted_by")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["user", "scheme"], name="uniq_user_scheme_shortlist")
        ]
