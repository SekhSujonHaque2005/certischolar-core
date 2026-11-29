from django.contrib import admin

from .models import EvaluationRecord


@admin.register(EvaluationRecord)
class EvaluationRecordAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "application",
        "trigger",
        "recomputed_percentage",
        "verified_annual_income",
        "result",
        "evaluated_by",
    )
    list_filter = ("result", "trigger")
    search_fields = ("application__application_number", "application__applicant__email")
    readonly_fields = (
        "id",
        "application",
        "evaluated_by",
        "trigger",
        "recomputed_percentage",
        "verified_annual_income",
        "result",
        "checks_json",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
