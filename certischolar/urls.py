from django.contrib import admin
from django.urls import include, path

from apps.documents import views as document_views
from apps.identity import views as identity_views

urlpatterns = [
    path("healthz", identity_views.healthz, name="healthz"),
    path("readyz", identity_views.readyz, name="readyz"),
    path("admin/", admin.site.urls),
    path("internal/v1/auth/", include("apps.identity.urls")),
    path("internal/v1/notify/", include("apps.notifications.urls")),
    path("api/v1/schemes/", include("apps.schemes.urls")),
    path("api/v1/marketplace/", include("apps.marketplace.urls")),
    path("api/v1/applications/", include("apps.documents.urls")),
    path("api/v1/documents/upload/", document_views.upload_document, name="documents-upload"),
    path("api/v1/reviewer/", include("apps.documents.reviewer_urls")),
    path("api/v1/committee/", include("apps.committees.urls")),
    path("api/v1/analytics/", include("apps.intelligence.urls")),
    path("api/v1/webhooks/notify/", include("apps.notifications.webhook_urls")),
]
