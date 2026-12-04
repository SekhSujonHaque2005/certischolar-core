from django.urls import path

from apps.documents import escalations, profiles
from apps.notifications import templates
from apps.schemes import views as scheme_views

from . import reports, schemes, support, users_admin, verification_views, views

urlpatterns = [
    path("institution/", views.institution_settings, name="institution-settings"),
    path("staff/", views.staff, name="institution-staff"),
    path("staff/provision/", verification_views.provision_staff, name="institution-staff-provision"),
    path("staff/<uuid:user_id>/", views.staff_detail, name="institution-staff-detail"),
    path("users/", users_admin.users_collection, name="institution-users"),
    path("users/<uuid:user_id>/", users_admin.user_detail, name="institution-user-detail"),
    path("users/<uuid:user_id>/password/", users_admin.user_password, name="institution-user-password"),
    path("verifications/", verification_views.verifications_list, name="institution-verifications"),
    path("verifications/<uuid:user_id>/", verification_views.verification_detail, name="institution-verification-detail"),
    path("verifications/<uuid:user_id>/decision/", verification_views.verification_decision, name="institution-verification-decision"),
    path("staff-invitations/", views.invitations, name="institution-invitations"),
    path("staff-invitations/<uuid:invitation_id>/", views.invitation, name="institution-invitation"),
    path("staff-invitations/<uuid:invitation_id>/resend/", views.resend_invitation, name="institution-invitation-resend"),
    path("departments/", views.department_collection, name="institution-departments"),
    path("departments/<uuid:item_id>/", views.department_detail, name="institution-department"),
    path("academic-cycles/", views.cycle_collection, name="institution-academic-cycles"),
    path("academic-cycles/<uuid:item_id>/", views.cycle_detail, name="institution-academic-cycle"),
    path("schemes/", schemes.managed_schemes, name="institution-schemes"),
    path("schemes/<slug:code>/", schemes.managed_scheme, name="institution-scheme"),
    path("scheme-changes/", schemes.scheme_changes, name="institution-scheme-changes"),
    path("scheme-changes/<uuid:change_id>/", schemes.scheme_change, name="institution-scheme-change"),
    path("scheme-changes/<uuid:change_id>/transition/", schemes.scheme_change_transition,
         name="institution-scheme-change-transition"),
    path("audit-events/", views.audit_events, name="institution-audit-events"),
    path("audit-events/export/", reports.export_audit, name="institution-audit-export"),
    path("reports/funnel/", reports.funnel, name="institution-funnel"),
    path("reports/funnel/export/", reports.export_funnel, name="institution-funnel-export"),
    path("notification-templates/", templates.templates, name="institution-notification-templates"),
    path("notification-templates/<uuid:template_id>/", templates.template_detail, name="institution-notification-template"),
    path("notification-templates/<uuid:template_id>/transition/", templates.template_transition,
         name="institution-notification-template-transition"),
    path("legal-holds/", support.legal_holds, name="institution-legal-holds"),
    path("legal-holds/<uuid:hold_id>/release/", support.release_hold, name="institution-release-hold"),
    path("document-profiles/", profiles.profiles, name="institution-document-profiles"),
    path("document-profiles/<uuid:profile_id>/", profiles.profile_detail, name="institution-document-profile"),
    path("document-profiles/<uuid:profile_id>/test/", profiles.profile_test, name="institution-test-document-profile"),
    path("document-profiles/<uuid:profile_id>/publish/", profiles.profile_publish, name="institution-publish-document-profile"),
    path("review-escalations/", escalations.escalation_queue, name="institution-review-escalations"),
]
