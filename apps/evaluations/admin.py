from django.contrib import admin

from certischolar.admin import ReadOnlyRecordAdmin

from .models import EvaluationRecord


@admin.register(EvaluationRecord)
class EvaluationRecordAdmin(ReadOnlyRecordAdmin):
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
