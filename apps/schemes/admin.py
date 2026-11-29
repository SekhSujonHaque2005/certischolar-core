from django.contrib import admin

from .models import ScholarshipScheme


@admin.action(description="Activate selected schemes")
def activate_schemes(modeladmin, request, queryset):
    queryset.update(is_active=True)


@admin.action(description="Close selected schemes")
def close_schemes(modeladmin, request, queryset):
    queryset.update(is_active=False)


@admin.register(ScholarshipScheme)
class ScholarshipSchemeAdmin(admin.ModelAdmin):
    actions = [activate_schemes, close_schemes]
    list_display = (
        "code",
        "title",
        "category",
        "academic_cycle",
        "min_percentage",
        "max_annual_income",
        "deadline",
        "is_active",
    )
    list_filter = ("is_active", "category", "academic_cycle", "requires_income_cert")
    search_fields = ("code", "title", "publisher", "description")
    ordering = ("deadline", "title")
