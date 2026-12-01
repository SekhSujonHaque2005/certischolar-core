from django.urls import path

from . import views

urlpatterns = [
    path("register", views.register_account, name="internal-auth-register"),
    path("verify", views.verify_credentials, name="internal-auth-verify"),
    path("oidc-sync", views.sync_oidc_user, name="internal-auth-oidc-sync"),
    path("oidc-link", views.link_oidc_account, name="internal-auth-oidc-link"),
    path("logout", views.record_gateway_logout, name="internal-auth-logout"),
    path("password-reset/request", views.request_password_reset, name="internal-auth-reset-request"),
    path("password-reset/confirm", views.confirm_password_reset, name="internal-auth-reset-confirm"),
    path("audit", views.record_audit_event, name="internal-auth-audit"),
    path("accept-invitation", views.accept_staff_invitation, name="internal-auth-accept-invitation"),
]
