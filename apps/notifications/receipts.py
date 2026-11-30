"""Durably record provider delivery outcomes without storing raw webhook payloads."""

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .models import EmailOutbox, ProviderDeliveryReceipt
from .state_machine import can_transition

DELIVERY_STATES = (EmailOutbox.STATUS_ACCEPTED, EmailOutbox.STATUS_DELIVERED, EmailOutbox.STATUS_BOUNCED)


def apply_receipts(row):
    if row.status not in DELIVERY_STATES or not row.provider_message_id:
        return
    pending = ProviderDeliveryReceipt.objects.filter(
        provider=row.provider_name, message_id=row.provider_message_id, applied_at__isnull=True
    )
    now = timezone.now()
    changed = False
    for receipt in pending:
        if can_transition(row.status, receipt.outcome):
            row.status = receipt.outcome
            if receipt.outcome == EmailOutbox.STATUS_BOUNCED:
                row.failure_reason = f"{receipt.provider} reported a delivery failure"
            changed = True
        receipt.applied_at = now
        receipt.save(update_fields=["applied_at"])
    if changed:
        row.save(update_fields=["status", "failure_reason", "updated_at"])


@transaction.atomic
def record_receipt(provider, event_id, message_id, outcome):
    receipt, created = ProviderDeliveryReceipt.objects.get_or_create(
        provider=provider, event_id=event_id, defaults={"message_id": message_id, "outcome": outcome}
    )
    if (receipt.message_id, receipt.outcome) != (message_id, outcome):
        return False
    row = EmailOutbox.objects.select_for_update().filter(
        provider_name=provider, provider_message_id=message_id, status__in=DELIVERY_STATES
    ).first()
    if row is not None:
        apply_receipts(row)
    return created


def reconcile_receipts(batch_size):
    matching = ProviderDeliveryReceipt.objects.filter(
        provider=OuterRef("provider_name"), message_id=OuterRef("provider_message_id"), applied_at__isnull=True
    )
    ids = list(EmailOutbox.objects.filter(status__in=DELIVERY_STATES).filter(Exists(matching)).values_list("id", flat=True)[:batch_size])
    for pk in ids:
        with transaction.atomic():
            row = EmailOutbox.objects.select_for_update().filter(pk=pk).first()
            if row is not None:
                apply_receipts(row)
    return len(ids)
