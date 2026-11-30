from django.urls import path

from apps.documents import escalations, profiles
from apps.notifications import templates

from . import reports, schemes, support, views

urlpatterns = [
    path("institution/", views.institution_settings, name="institution-settings"),
    path("staff/", views.staff, name="institution-staff"),
    path("staff/<uuid:user_id>/", views.staff_detail, name="institution-staff-detail"),
    path("staff-invitations/", views.invitations, name="institution-invitations"),
    path("staff-invitations/<uuid:invitation_id>/", views.invitation, name="institution-invitation"),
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
