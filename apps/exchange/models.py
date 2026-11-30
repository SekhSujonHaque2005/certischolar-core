"""Purpose-bound passport disclosures and partner sandbox records."""

import uuid

from django.conf import settings
from django.db import models


class PartnerClient(models.Model):
    class Status(models.TextChoices):
        PROPOSED = "PROPOSED"
        APPROVED = "APPROVED"
        SUSPENDED = "SUSPENDED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institution = models.ForeignKey("institutions.Institution", on_delete=models.PROTECT)
    name = models.CharField(max_length=160)
    contract_reference = models.CharField(max_length=200)
    fields = models.JSONField(default=list)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PROPOSED)
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]
        permissions = [("approve_partner", "Approve and credential institutional partners")]
        constraints = [models.UniqueConstraint(fields=["institution", "name"], name="cs_partner_name_unique")]


class PartnerKey(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    partner = models.ForeignKey(PartnerClient, on_delete=models.PROTECT, related_name="keys")
    label = models.CharField(max_length=80)
    digest = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]


class PassportConsent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    passport = models.ForeignKey("committees.ScholarPassport", on_delete=models.PROTECT, related_name="disclosure_consents")
    partner = models.ForeignKey(PartnerClient, on_delete=models.PROTECT)
    purpose = models.CharField(max_length=32)
    fields = models.JSONField()
    snapshot_digest = models.CharField(max_length=64)
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]


class PartnerReferral(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING"
        DELIVERED = "DELIVERED"
        ACKNOWLEDGED = "ACKNOWLEDGED"
        CLOSED = "CLOSED"
        CANCELLED = "CANCELLED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    consent = models.OneToOneField(PassportConsent, on_delete=models.PROTECT, related_name="referral")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "id"]


class DisclosureReceipt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    referral = models.OneToOneField(PartnerReferral, on_delete=models.PROTECT, related_name="receipt")
    partner_key = models.ForeignKey(PartnerKey, on_delete=models.PROTECT)
    payload_digest = models.CharField(max_length=64)
    fields = models.JSONField()
    request_id = models.CharField(max_length=32)
    delivered_at = models.DateTimeField(auto_now_add=True)


class SandboxEventSubscription(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    partner = models.ForeignKey(PartnerClient, on_delete=models.PROTECT, related_name="subscriptions")
    event_types = models.JSONField()
    encrypted_signing_key = models.TextField()
    revoked_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [models.UniqueConstraint(fields=["partner"], condition=models.Q(revoked_at__isnull=True),
                                               name="cs_one_active_partner_subscription")]


class SandboxPartnerEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    subscription = models.ForeignKey(SandboxEventSubscription, on_delete=models.PROTECT, related_name="events")
    referral = models.ForeignKey(PartnerReferral, on_delete=models.PROTECT)
    event_type = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)
    acknowledged_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [models.UniqueConstraint(fields=["subscription", "referral", "event_type"],
                                               name="cs_partner_referral_event_unique")]


class SandboxEventDelivery(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(SandboxPartnerEvent, on_delete=models.PROTECT, related_name="deliveries")
    partner_key = models.ForeignKey(PartnerKey, on_delete=models.PROTECT)
    payload_digest = models.CharField(max_length=64)
    request_id = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
