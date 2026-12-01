"""Durable PostgreSQL EmailOutbox model with ephemeral encrypted secret storage."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from .crypto import decrypt_secret, encrypt_secret


class EmailOutbox(models.Model):
    STATUS_PENDING = "pending"
    STATUS_PUBLISHED = "published"
    STATUS_IN_FLIGHT = "in_flight"
    STATUS_RETRYING = "retrying"
    STATUS_ACCEPTED = "accepted"
    STATUS_DELIVERED = "delivered"
    STATUS_FAILED = "failed"
    STATUS_DEAD_LETTERED = "dead_lettered"
    STATUS_BOUNCED = "bounced"

    STATUS_CHOICES = (
        (STATUS_PENDING, "Pending"),
        (STATUS_PUBLISHED, "Published"),
        (STATUS_IN_FLIGHT, "In Flight"),
        (STATUS_RETRYING, "Retrying"),
        (STATUS_ACCEPTED, "Accepted"),
        (STATUS_DELIVERED, "Delivered"),
        (STATUS_FAILED, "Failed"),
        (STATUS_DEAD_LETTERED, "Dead Lettered"),
        (STATUS_BOUNCED, "Bounced"),
    )

    PRIORITY_CRITICAL = "critical"
    PRIORITY_HIGH = "high"
    PRIORITY_NORMAL = "normal"
    PRIORITY_CHOICES = (
        (PRIORITY_CRITICAL, "Critical"),
        (PRIORITY_HIGH, "High"),
        (PRIORITY_NORMAL, "Normal"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    to_email = models.EmailField(db_index=True)
    template_name = models.CharField(max_length=64, db_index=True)
    template_revision = models.ForeignKey("NotificationTemplate", null=True, on_delete=models.PROTECT)
    tenant_id = models.CharField(max_length=64, blank=True, db_index=True)
    context_json = models.JSONField(default=dict)
    encrypted_secret = models.TextField(null=True, blank=True)

    priority = models.CharField(max_length=16, choices=PRIORITY_CHOICES, default=PRIORITY_NORMAL, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)

    provider_name = models.CharField(max_length=32, blank=True, default="")
    provider_message_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    failure_reason = models.TextField(blank=True, default="")

    attempt_count = models.PositiveIntegerField(default=0)
    last_published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True, db_index=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "notifications_email_outbox"
        ordering = ["-created_at"]
        verbose_name = "Email Outbox"
        verbose_name_plural = "Email Outbox"
        indexes = [
            models.Index(fields=["status", "created_at"], name="cs_outbox_status_created_idx"),
            models.Index(fields=["status", "next_attempt_at"], name="cs_outbox_status_next_idx"),
            models.Index(fields=["status", "expires_at"], name="cs_outbox_status_expiry_idx"),
            models.Index(fields=["provider_name", "provider_message_id"], name="cs_outbox_provider_msg_idx"),
        ]

    def set_secret(self, secret: str | None) -> None:
        self.encrypted_secret = encrypt_secret(secret) if secret else None

    def get_secret(self) -> str | None:
        return decrypt_secret(self.encrypted_secret) if self.encrypted_secret else None

    def scrub_secret(self) -> None:
        if self.encrypted_secret:
            self.encrypted_secret = None
            self.save(update_fields=["encrypted_secret", "updated_at"])

    def is_terminal(self) -> bool:
        return self.status in {
            self.STATUS_ACCEPTED,
            self.STATUS_DELIVERED,
            self.STATUS_FAILED,
            self.STATUS_DEAD_LETTERED,
            self.STATUS_BOUNCED,
        }

    def __str__(self) -> str:
        return f"EmailOutbox {self.id} -> {self.to_email} [{self.status}]"


class ProviderDeliveryReceipt(models.Model):
    provider = models.CharField(max_length=32)
    event_id = models.CharField(max_length=128)
    message_id = models.CharField(max_length=255)
    outcome = models.CharField(max_length=20, choices=EmailOutbox.STATUS_CHOICES)
    received_at = models.DateTimeField(auto_now_add=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["received_at", "id"]
        constraints = [models.UniqueConstraint(fields=["provider", "event_id"], name="cs_delivery_provider_event_unique")]
        indexes = [
            models.Index(fields=["provider", "message_id", "applied_at"], name="cs_receipt_provider_msg_idx"),
            models.Index(fields=["applied_at", "received_at"], name="cs_receipt_pending_idx"),
        ]


class OutboxReplayRequest(models.Model):
    job = models.ForeignKey(EmailOutbox, on_delete=models.PROTECT, related_name="replay_requests")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    status_before = models.CharField(max_length=20, choices=EmailOutbox.STATUS_CHOICES)
    requested_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-requested_at", "id"]
        indexes = [models.Index(fields=["job", "-requested_at"], name="cs_outbox_replay_audit_idx")]


class NotificationTemplate(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT"
        PUBLISHED = "PUBLISHED"
        SUPERSEDED = "SUPERSEDED"
        RETIRED = "RETIRED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey("institutions.Institution", on_delete=models.PROTECT)
    name = models.CharField(max_length=64)
    version = models.PositiveIntegerField()
    subject = models.CharField(max_length=160)
    text = models.CharField(max_length=4000)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "-version", "pk"]
        permissions = [("approve_notification_template", "Approve tenant email template versions")]
        constraints = [
            models.UniqueConstraint(fields=["institution", "name", "version"], name="cs_notify_template_version_unique"),
            models.UniqueConstraint(fields=["institution", "name"], condition=models.Q(status="PUBLISHED"),
                                    name="cs_notify_template_one_published"),
        ]


class InboxNotification(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    application = models.ForeignKey("documents.Application", null=True, blank=True, on_delete=models.CASCADE)
    kind = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [models.Index(fields=["recipient", "read_at", "-created_at"], name="cs_inbox_recipient_read_idx")]


class DeadlineReminder(models.Model):
    class Kind(models.TextChoices):
        APPLICATION = "APPLICATION"
        SHORTLIST = "SHORTLIST"

    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    resource_id = models.UUIDField()
    kind = models.CharField(max_length=16, choices=Kind.choices)
    deadline = models.DateField()
    queued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["student", "resource_id", "kind", "deadline"], name="cs_unique_opt_in_reminder",
        )]
