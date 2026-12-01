from django.contrib import admin
from django.conf import settings
from django.urls import include, path

from apps.documents import views as document_views
from apps.documents.provider_sandbox import complete_provider_check, provider_checks, sandbox_authorize
from apps.documents.reprocessing import archived_ocr_run, ocr_runs
from apps.documents.source_checks import document_source_check, document_source_checks
from apps.documents.verification import document_verification
from apps.identity import account_views, views as identity_views
from apps.notifications import inbox

urlpatterns = [
    path("", identity_views.service_root, name="service-root"),
    path("healthz", identity_views.healthz, name="healthz"),
    path("readyz", identity_views.readyz, name="readyz"),
    path("internal/v1/auth/", include("apps.identity.urls")),
    path("internal/v1/notify/", include("apps.notifications.urls")),
    path("api/v1/auth/session/", identity_views.portal_session, name="portal-session"),
    path("api/v1/account/", include("apps.identity.account_urls")),
    path("api/v1/ai/assist/", account_views.ai_assist, name="ai-assist"),
    path("api/v1/admin/", include("apps.institutions.urls")),
    path("api/v1/policy/", include("apps.institutions.policy_urls")),
    path("api/v1/support/", include("apps.institutions.support_urls")),
    path("api/v1/schemes/", include("apps.schemes.urls")),
    path("api/v1/marketplace/", include("apps.marketplace.urls")),
    path("api/v1/agencies/", include("apps.marketplace.agency_urls")),
    path("api/v1/sources/", include("apps.marketplace.source_urls")),
    path("api/v1/partners/", include("apps.exchange.partner_urls")),
    path("api/v1/passports/", include("apps.exchange.passport_urls")),
    path("api/v1/applications/", include("apps.documents.urls")),
    path("api/v1/documents/vault/", document_views.document_vault, name="documents-vault"),
    path("api/v1/documents/upload/", document_views.upload_document, name="documents-upload"),
    path("api/v1/documents/<uuid:document_id>/", document_views.document_detail, name="document-detail"),
    path("api/v1/documents/<uuid:document_id>/ocr-runs/", ocr_runs, name="document-ocr-runs"),
    path("api/v1/documents/<uuid:document_id>/ocr-runs/<int:revision_id>/", archived_ocr_run, name="document-ocr-archive"),
    path("api/v1/documents/<uuid:document_id>/provider-checks/", provider_checks, name="document-provider-checks"),
    path("api/v1/documents/<uuid:document_id>/provider-checks/<uuid:attempt_id>/sandbox-authorize/",
         sandbox_authorize, name="document-provider-sandbox-authorization"),
    path("api/v1/documents/<uuid:document_id>/provider-checks/<uuid:attempt_id>/complete/",
         complete_provider_check, name="document-provider-check-completion"),
    path("api/v1/documents/<uuid:document_id>/content/", document_views.document_content, name="document-content"),
    path("api/v1/documents/<uuid:document_id>/verification/", document_verification, name="document-verification"),
    path("api/v1/documents/<uuid:document_id>/source-checks/", document_source_checks, name="document-source-checks"),
    path("api/v1/documents/<uuid:document_id>/source-checks/<uuid:check_id>/", document_source_check,
         name="document-source-check"),
    path("api/v1/reviewer/", include("apps.documents.reviewer_urls")),
    path("api/v1/committee/", include("apps.committees.urls")),
    path("api/v1/analytics/", include("apps.intelligence.urls")),
    path("api/v1/notifications/inbox/", inbox.list_inbox, name="notification-inbox"),
    path("api/v1/notifications/inbox/read-all/", inbox.mark_all_read, name="notification-mark-all-read"),
    path("api/v1/notifications/inbox/<uuid:notification_id>/read/", inbox.mark_read, name="notification-mark-read"),
    path("api/v1/webhooks/notify/", include("apps.notifications.webhook_urls")),
]

if settings.DJANGO_ADMIN_ENABLED:
    urlpatterns.append(path("admin/", admin.site.urls))
