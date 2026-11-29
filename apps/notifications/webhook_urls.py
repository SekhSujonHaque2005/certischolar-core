from django.urls import path

from . import views

urlpatterns = [
    path("brevo/", views.brevo_webhook, name="notify-webhook-brevo"),
    path("resend/", views.resend_webhook, name="notify-webhook-resend"),
]
