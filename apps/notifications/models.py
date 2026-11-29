"""Durable PostgreSQL EmailOutbox model with ephemeral encrypted secret storage."""
import uuid

from django.db import models
from django.utils import timezone

from .crypto import decrypt_secret, encrypt_secret


class EmailOutbox(models.Model):
    STATUS_PENDING = "pending"
    STATUS_PUBLISHED = "published"
    STATUS_IN_FLIGHT = "in_flight"
    STATUS_RETRYING = "retrying"
    STATUS_ACCEPTED = "accepted"
    STATUS_FAILED = "failed"
    STATUS_DEAD_LETTERED = "dead_lettered"
    STATUS_BOUNCED = "bounced"

    STATUS_CHOICES = (
        (STATUS_PENDING, "Pending"),
        (STATUS_PUBLISHED, "Published"),
        (STATUS_IN_FLIGHT, "In Flight"),
        (STATUS_RETRYING, "Retrying"),
        (STATUS_ACCEPTED, "Accepted"),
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
            self.STATUS_FAILED,
            self.STATUS_DEAD_LETTERED,
            self.STATUS_BOUNCED,
        }

    def __str__(self) -> str:
        return f"EmailOutbox {self.id} -> {self.to_email} [{self.status}]"
