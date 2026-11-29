from django.contrib import admin

from .models import Application, Document, ExtractedField


class DocumentInline(admin.TabularInline):
    model = Document
    extra = 0
    fields = ("doc_type", "file_name", "status", "aggregate_confidence", "sha256_checksum", "uploaded_at")
    readonly_fields = ("sha256_checksum", "uploaded_at")


class ExtractedFieldInline(admin.TabularInline):
    model = ExtractedField
    extra = 0
    fields = ("field_name", "extracted_value", "confidence", "corrected_value", "is_corrected", "page_number")


@admin.register(Application)
class ApplicationAdmin(admin.ModelAdmin):
    inlines = [DocumentInline]
    list_display = (
        "application_number",
        "applicant",
        "scheme",
        "status",
        "declared_percentage",
        "recomputed_percentage",
        "rule_engine_result",
        "submitted_at",
    )
    list_filter = ("status", "rule_engine_result", "scheme")
    search_fields = ("application_number", "applicant__email", "applicant__reg_id", "scheme__code")
    readonly_fields = ("id", "application_number", "created_at", "updated_at")


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    inlines = [ExtractedFieldInline]
    list_display = ("application", "doc_type", "file_name", "status", "aggregate_confidence", "uploaded_at")
    list_filter = ("doc_type", "status")
    search_fields = ("application__application_number", "file_name", "sha256_checksum")
    readonly_fields = ("id", "sha256_checksum", "uploaded_at")


@admin.register(ExtractedField)
class ExtractedFieldAdmin(admin.ModelAdmin):
    list_display = ("document", "field_name", "extracted_value", "confidence", "is_corrected", "corrected_value")
    list_filter = ("is_corrected", "field_name")
    search_fields = ("document__application__application_number", "field_name", "extracted_value")
