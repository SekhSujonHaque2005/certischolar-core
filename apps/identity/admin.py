"""Django Admin registrations for CertiScholar users, reset tokens, and audit trail."""
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import UserChangeForm, UserCreationForm

from .models import AuthAuditEvent, PasswordResetToken, Role, User

admin.site.site_header = "CertiScholar Institutional Admin"
admin.site.site_title = "CertiScholar Core"
admin.site.index_title = "CS-SRS-002 Operations & Identity Console"


class IdentityUserCreationForm(UserCreationForm):
    class Meta:
        model = User
        fields = ("email", "full_name", "reg_id", "role", "tenant_id")


class IdentityUserChangeForm(UserChangeForm):
    class Meta:
        model = User
        fields = "__all__"


class AuthAuditEventInline(admin.TabularInline):
    model = AuthAuditEvent
    fields = ("created_at", "event_type", "outcome", "provider", "ip_address", "detail")
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.action(description="Assign role: Reviewer")
def make_reviewer(modeladmin, request, queryset):
    queryset.update(role=Role.REVIEWER)


@admin.action(description="Assign role: Committee")
def make_committee(modeladmin, request, queryset):
    queryset.update(role=Role.COMMITTEE)


@admin.action(description="Assign role: Student")
def make_student(modeladmin, request, queryset):
    queryset.update(role=Role.STUDENT)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    form = IdentityUserChangeForm
    add_form = IdentityUserCreationForm
    inlines = [AuthAuditEventInline]
    actions = [make_student, make_reviewer, make_committee]

    list_display = (
        "email",
        "full_name",
        "reg_id",
        "role",
        "auth_provider",
        "email_verified",
        "is_active",
        "last_login",
        "created_at",
    )
    list_filter = ("role", "auth_provider", "email_verified", "is_active", "is_staff")
    search_fields = ("email", "full_name", "reg_id", "oidc_subject")
    ordering = ("-created_at",)
    readonly_fields = ("id", "last_login", "created_at", "updated_at")

    fieldsets = (
        ("Credentials", {"fields": ("id", "email", "password")}),
        ("Institutional Profile", {"fields": ("full_name", "reg_id", "role", "tenant_id")}),
        ("SSO & Verification", {"fields": ("auth_provider", "oidc_subject", "email_verified")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Timestamps", {"fields": ("last_login", "created_at", "updated_at")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "full_name",
                    "reg_id",
                    "role",
                    "tenant_id",
                    "password1",
                    "password2",
                ),
            },
        ),
    )


@admin.register(AuthAuditEvent)
class AuthAuditEventAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "event_type",
        "outcome",
        "email_attempted",
        "role",
        "provider",
        "ip_address",
        "detail",
    )
    list_filter = ("event_type", "outcome", "provider", "role")
    search_fields = ("email_attempted", "detail", "ip_address", "user__email", "user__reg_id")
    date_hierarchy = "created_at"
    readonly_fields = (
        "id",
        "created_at",
        "event_type",
        "outcome",
        "user",
        "email_attempted",
        "role",
        "provider",
        "ip_address",
        "user_agent",
        "detail",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PasswordResetToken)
class PasswordResetTokenAdmin(admin.ModelAdmin):
    list_display = ("user", "created_at", "expires_at", "used_at", "attempts")
    list_filter = ("used_at",)
    search_fields = ("user__email", "user__reg_id")
    readonly_fields = ("id", "user", "code_hash", "created_at", "expires_at", "used_at", "attempts")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
