from django.contrib import admin
from django.utils.html import format_html

from .models import EmailOutbox
from .publisher import publish_outbox_to_stream


@admin.register(EmailOutbox)
class EmailOutboxAdmin(admin.ModelAdmin):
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
    readonly_fields = (
        "id",
        "encrypted_secret",
        "created_at",
        "updated_at",
        "last_published_at",
        "accepted_at",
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

    @admin.action(description="Re-publish selected jobs to Redis Stream")
    def republish_to_stream(self, request, queryset):
        count = 0
        for row in queryset:
            if not row.is_terminal() and publish_outbox_to_stream(row.id):
                count += 1
        self.message_user(request, f"Re-published {count} email job(s) to Redis Stream.")
