from django.contrib import admin
from django.urls import include, path

from apps.identity import views as identity_views

urlpatterns = [
    path("healthz", identity_views.healthz, name="healthz"),
    path("readyz", identity_views.readyz, name="readyz"),
    path("admin/", admin.site.urls),
    path("internal/v1/auth/", include("apps.identity.urls")),
    path("api/v1/schemes/", include("apps.schemes.urls")),
    path("api/v1/marketplace/", include("apps.marketplace.urls")),
]
