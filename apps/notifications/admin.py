from datetime import timedelta

from django.contrib import admin
from django.db import transaction
from django.utils import timezone
from django.utils.html import format_html

from certischolar.admin import ReadOnlyRecordAdmin

from .models import EmailOutbox, OutboxReplayRequest
from .publisher import publish_outbox_to_stream


@admin.register(EmailOutbox)
class EmailOutboxAdmin(ReadOnlyRecordAdmin):
    list_display = (
        "id_short",
        "to_email",
        "template_name",
        "colored_status",
        "priority",
        "provider_name",
        "provider_msg_short",
        "attempt_count",
        "created_at",
        "accepted_at",
    )
    list_filter = ("status", "priority", "provider_name", "template_name", "created_at")
    search_fields = ("id", "to_email", "template_name", "provider_message_id")
    fields = (
        "id", "to_email", "template_name", "status", "priority", "provider_name",
        "provider_message_id", "attempt_count", "last_published_at", "next_attempt_at",
        "accepted_at", "expires_at", "created_at", "updated_at",
    )
    ordering = ("-created_at",)
    actions = ["republish_to_stream"]

    @admin.display(description="Outbox ID")
    def id_short(self, obj):
        return str(obj.id)[:8] + "..."

    @admin.display(description="Provider Msg ID")
    def provider_msg_short(self, obj):
        if not obj.provider_message_id:
            return "-"
        return obj.provider_message_id if len(obj.provider_message_id) <= 24 else obj.provider_message_id[:21] + "..."

    @admin.display(description="Status")
    def colored_status(self, obj):
        colors = {
            EmailOutbox.STATUS_ACCEPTED: "#10b981",
            EmailOutbox.STATUS_PUBLISHED: "#3b82f6",
            EmailOutbox.STATUS_IN_FLIGHT: "#8b5cf6",
            EmailOutbox.STATUS_PENDING: "#f59e0b",
            EmailOutbox.STATUS_RETRYING: "#f97316",
            EmailOutbox.STATUS_FAILED: "#ef4444",
            EmailOutbox.STATUS_DEAD_LETTERED: "#b91c1c",
            EmailOutbox.STATUS_BOUNCED: "#6b7280",
        }
        color = colors.get(obj.status, "#6b7280")
        return format_html(
            '<span style="background:{};color:#fff;padding:3px 8px;border-radius:6px;font-weight:600;font-size:11px;text-transform:uppercase;">{}</span>',
            color,
            obj.status.replace("_", " "),
        )

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_replay_permission(self, request):
        return request.user.is_superuser

    @admin.action(permissions=["replay"], description="Recover pending or stale published jobs")
    def republish_to_stream(self, request, queryset):
        if not self.has_replay_permission(request):
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied
        count = 0
        now = timezone.now()
        stale = now - timedelta(minutes=2)
        for job_id in queryset.order_by("pk").values_list("pk", flat=True)[:100]:
            with transaction.atomic():
                row = EmailOutbox.objects.select_for_update().get(pk=job_id)
                eligible = row.status == EmailOutbox.STATUS_PENDING or (
                    row.status == EmailOutbox.STATUS_PUBLISHED and (row.last_published_at or row.created_at) <= stale
                )
                if not eligible or (row.expires_at and row.expires_at <= now):
                    continue
                if row.replay_requests.filter(requested_at__gt=stale).exists():
                    continue
                OutboxReplayRequest.objects.create(job=row, requested_by=request.user, status_before=row.status)
                transaction.on_commit(lambda oid=row.pk: publish_outbox_to_stream(oid))
                count += 1
        self.message_user(request, f"Recorded {count} outbox recovery request(s).")
