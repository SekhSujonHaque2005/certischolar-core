"""Institutional identity, recovery token, and immutable auth audit models."""
import uuid

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models


class Role(models.TextChoices):
    STUDENT = "student", "Student"
    REVIEWER = "reviewer", "Reviewer"
    COMMITTEE = "committee", "Committee"
    ADMIN = "admin", "Admin"
    AGENCY = "agency", "CSR Agency"


class AuthProvider(models.TextChoices):
    PASSWORD = "password", "Email / Reg ID"
    OIDC = "oidc", "SSO (OIDC)"
    HYBRID = "hybrid", "Email + SSO"


class UserManager(BaseUserManager):
    """Custom manager keyed by normalized email with optional LPU registration ID."""

    def create_user(self, email: str, password: str | None = None, **extra_fields):
        normalized_email = self.normalize_email(email or "").strip().lower()
        if not normalized_email:
            raise ValueError("Users must have an email address")

        reg_id = extra_fields.get("reg_id")
        extra_fields["reg_id"] = reg_id.strip().upper() if isinstance(reg_id, str) and reg_id.strip() else None

        user = self.model(email=normalized_email, **extra_fields)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_superuser(self, email: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault("role", Role.ADMIN)
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("email_verified", True)
        if not extra_fields.get("is_staff") or not extra_fields.get("is_superuser"):
            raise ValueError("Superuser must have is_staff=True and is_superuser=True")
        return self.create_user(email=email, password=password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    """Canonical CertiScholar institutional identity stored in PostgreSQL."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True, max_length=254)
    reg_id = models.CharField(max_length=32, unique=True, null=True, blank=True)
    full_name = models.CharField(max_length=160)
    given_name = models.CharField(max_length=80, blank=True)
    family_name = models.CharField(max_length=80, blank=True)
    nickname = models.CharField(max_length=80, blank=True)
    picture_url = models.URLField(max_length=500, blank=True)
    role = models.CharField(max_length=24, choices=Role.choices, default=Role.STUDENT, db_index=True)
    auth_provider = models.CharField(
        max_length=24, choices=AuthProvider.choices, default=AuthProvider.PASSWORD
    )
    oidc_issuer = models.CharField(max_length=255, blank=True)
    oidc_subject = models.CharField(max_length=255, null=True, blank=True, db_index=True)
    oidc_groups = models.JSONField(default=list, blank=True)
    last_oidc_acr = models.CharField(max_length=120, blank=True)
    last_oidc_auth_at = models.DateTimeField(null=True, blank=True)
    last_login_ip = models.GenericIPAddressField(null=True, blank=True)
    last_login_provider = models.CharField(max_length=24, blank=True)
    login_count = models.PositiveIntegerField(default=0)
    password_failed_attempts = models.PositiveSmallIntegerField(default=0)
    password_locked_until = models.DateTimeField(null=True, blank=True)
    admin_notes = models.TextField(blank=True)
    tenant_id = models.CharField(max_length=64, default="lpu-main")
    email_verified = models.BooleanField(default=False)
    session_revoked_before = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["full_name"]

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["oidc_issuer", "oidc_subject"],
                condition=models.Q(oidc_subject__isnull=False) & ~models.Q(oidc_issuer=""),
                name="uniq_identity_oidc_issuer_sub",
            )
        ]

    def save(self, *args, **kwargs):
        self.email = (self.email or "").strip().lower()
        if isinstance(self.reg_id, str):
            cleaned = self.reg_id.strip().upper()
            self.reg_id = cleaned or None
        super().save(*args, **kwargs)

    @property
    def session_version(self) -> str:
        revoked_at = self.session_revoked_before
        if revoked_at is None:
            return "0"
        return str(int(revoked_at.timestamp()) * 1_000_000 + revoked_at.microsecond)

    def to_claims(self) -> dict:
        return {
            "user_id": str(self.id),
            "session_version": self.session_version,
            "tenant_id": self.tenant_id,
            "email": self.email,
            "reg_id": self.reg_id or "",
            "name": self.full_name,
            "primary_role": self.role,
            "roles": [self.role],
            "auth_provider": self.auth_provider,
            "email_verified": self.email_verified,
            "acr": self.last_oidc_acr,
            "auth_time": int(self.last_oidc_auth_at.timestamp()) if self.last_oidc_auth_at else 0,
        }

    def __str__(self) -> str:
        return f"{self.email} ({self.role})"


class PasswordResetToken(models.Model):
    """Single-use expiring password recovery code hashed with SHA-256."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reset_tokens")
    code_hash = models.CharField(max_length=64, db_index=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"ResetToken({self.user.email}, used={self.used_at is not None})"


class EnrollmentConsent(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="enrollment_consents")
    notice_version = models.CharField(max_length=64)
    accepted_at = models.DateTimeField(auto_now_add=True)
    request_id = models.CharField(max_length=32)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "notice_version"], name="cs_enrollment_notice_unique")]


class AuthAuditEvent(models.Model):
    """Append-only authentication and identity activity log."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_type = models.CharField(max_length=48, db_index=True)
    outcome = models.CharField(max_length=24, db_index=True)
    user = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_events"
    )
    email_attempted = models.CharField(max_length=254, blank=True, db_index=True)
    role = models.CharField(max_length=24, blank=True)
    provider = models.CharField(max_length=24, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    detail = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Auth Audit Event"
        verbose_name_plural = "Auth Audit Events"

    def __str__(self) -> str:
        actor = self.user.email if self.user_id else (self.email_attempted or "anonymous")
        return f"[{self.created_at:%Y-%m-%d %H:%M}] {self.event_type} ({self.outcome}) - {actor}"


class RevokedGatewaySession(models.Model):
    """Stores revoked gateway session IDs until their maximum lifetime expires."""

    sid = models.CharField(max_length=128, primary_key=True)
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.CASCADE, related_name="revoked_sessions")
    revoked_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-revoked_at"]

    def __str__(self) -> str:
        return f"RevokedSession({self.sid[:12]}...)"


DEFAULT_USER_SETTINGS = {
    "emailNotifications": True,
    "inAppNotifications": True,
    "deadlineReminders": True,
    "locale": "en",
    "fontScale": 100,
    "density": "comfortable",
    "reducedMotion": False,
    "personalization": True,
}


class UserProfile(models.Model):
    """Unified persisted profile, avatar, and role settings across all 5 portals."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True, related_name="profile")
    phone = models.CharField(max_length=32, blank=True)
    city = models.CharField(max_length=80, blank=True)
    state = models.CharField(max_length=80, blank=True)
    bio = models.TextField(blank=True)
    department = models.CharField(max_length=120, blank=True)
    education_level = models.CharField(max_length=80, blank=True)
    category_code = models.CharField(max_length=32, blank=True)
    gender = models.CharField(max_length=32, blank=True)
    default_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    default_annual_income = models.PositiveIntegerField(null=True, blank=True)
    designation = models.CharField(max_length=120, blank=True)
    organisation_name = models.CharField(max_length=160, blank=True)
    avatar_bytes = models.BinaryField(null=True, blank=True)
    avatar_mime = models.CharField(max_length=64, blank=True)
    settings_json = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def merged_settings(self) -> dict:
        data = dict(DEFAULT_USER_SETTINGS)
        if isinstance(self.settings_json, dict):
            data.update(self.settings_json)
        return data

    def completeness(self) -> int:
        checks = [
            bool(self.user.full_name.strip()),
            bool(self.phone.strip()),
            bool(self.city.strip()),
            bool(self.state.strip()),
            bool(self.bio.strip()),
        ]
        if self.user.role == Role.STUDENT:
            checks.extend([
                bool(self.user.reg_id),
                bool(self.department.strip()),
                self.default_percentage is not None,
                self.default_annual_income is not None,
            ])
        elif self.user.role == Role.AGENCY:
            checks.extend([bool(self.organisation_name.strip()), bool(self.designation.strip())])
        else:
            checks.extend([bool(self.department.strip()), bool(self.designation.strip())])
        return round((sum(1 for ok in checks if ok) / max(1, len(checks))) * 100)


class OnboardingVerification(models.Model):
    """Glazzarto-inspired identity & authority verification gate before live actions."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending Document Upload"
        SUBMITTED = "submitted", "Submitted"
        UNDER_REVIEW = "under_review", "Under Admin Review"
        VERIFIED = "verified", "Verified"
        REJECTED = "rejected", "Rejected"

    class KycStatus(models.TextChoices):
        UNVERIFIED = "unverified", "Unverified"
        IN_REVIEW = "in_review", "In Review"
        APPROVED = "approved", "Approved"
        ACTION_REQUIRED = "action_required", "Action Required"
        REJECTED = "rejected", "Rejected"

    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True, related_name="onboarding")
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING, db_index=True)
    kyc_status = models.CharField(max_length=24, choices=KycStatus.choices, default=KycStatus.UNVERIFIED)
    document_type = models.CharField(max_length=64, blank=True)
    file_name = models.CharField(max_length=255, blank=True)
    mime_type = models.CharField(max_length=100, blank=True)
    file_bytes = models.BinaryField(null=True, blank=True)
    sha256_checksum = models.CharField(max_length=64, blank=True, db_index=True)
    declared_data = models.JSONField(default=dict, blank=True)
    ocr_summary = models.JSONField(default=dict, blank=True)
    risk_score = models.PositiveSmallIntegerField(default=0)
    risk_level = models.CharField(max_length=16, default="LOW")
    risk_factors = models.JSONField(default=list, blank=True)
    rejection_reason = models.TextField(blank=True)
    reviewer_notes = models.TextField(blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="reviewed_onboardings"
    )
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def is_verified(self) -> bool:
        return self.status == self.Status.VERIFIED and self.kyc_status == self.KycStatus.APPROVED

    @property
    def can_upload(self) -> bool:
        if self.is_verified:
            return False
        if self.status == self.Status.PENDING and not self.file_bytes:
            return True
        return self.kyc_status == self.KycStatus.ACTION_REQUIRED

    def to_summary(self, *, include_ocr: bool = True) -> dict:
        data = {
            "userId": str(self.user_id),
            "status": self.status,
            "kycStatus": self.kyc_status,
            "isVerified": self.is_verified,
            "canUpload": self.can_upload,
            "reuploadAllowed": self.kyc_status == self.KycStatus.ACTION_REQUIRED,
            "documentType": self.document_type,
            "fileName": self.file_name,
            "mimeType": self.mime_type,
            "hasDocument": bool(self.file_bytes),
            "documentUrl": f"/api/v1/account/onboarding/{self.user_id}/document/" if self.file_bytes else None,
            "declaredData": self.declared_data,
            "riskScore": self.risk_score,
            "riskLevel": self.risk_level,
            "riskFactors": self.risk_factors,
            "rejectionReason": self.rejection_reason,
            "reviewerNotes": self.reviewer_notes,
            "submittedAt": self.submitted_at.isoformat() if self.submitted_at else None,
            "reviewedAt": self.reviewed_at.isoformat() if self.reviewed_at else None,
            "updatedAt": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_ocr:
            data["ocrSummary"] = self.ocr_summary
        return data
