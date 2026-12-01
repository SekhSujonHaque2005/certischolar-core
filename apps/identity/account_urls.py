from django.urls import path

from . import account_views

urlpatterns = [
    path("profile/", account_views.account_profile, name="account-profile"),
    path("avatar/", account_views.account_avatar, name="account-avatar"),
    path("avatar/<uuid:user_id>/", account_views.account_avatar_image, name="account-avatar-image"),
    path("settings/", account_views.account_settings, name="account-settings"),
    path("change-password/", account_views.account_change_password, name="account-change-password"),
    path("onboarding/", account_views.account_onboarding, name="account-onboarding"),
    path("onboarding/<uuid:user_id>/document/", account_views.account_onboarding_document, name="account-onboarding-document"),
]
