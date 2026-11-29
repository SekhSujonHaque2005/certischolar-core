from django.contrib import admin

from .models import DonorTrust, GrantPledge


class GrantPledgeInline(admin.TabularInline):
    model = GrantPledge
    extra = 0
    fields = ("scheme_code", "academic_cycle", "committed_amount_inr", "beneficiary_cap", "status")


@admin.register(DonorTrust)
class DonorTrustAdmin(admin.ModelAdmin):
    inlines = [GrantPledgeInline]
    list_display = ("name", "contact_email", "focus_area", "budget_inr", "disbursed_inr", "is_verified")
    list_filter = ("is_verified",)
    search_fields = ("name", "slug", "contact_email", "focus_area")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(GrantPledge)
class GrantPledgeAdmin(admin.ModelAdmin):
    list_display = ("trust", "scheme_code", "academic_cycle", "committed_amount_inr", "beneficiary_cap", "status")
    list_filter = ("status", "academic_cycle")
    search_fields = ("trust__name", "scheme_code")
