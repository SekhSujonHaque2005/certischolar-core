from django.urls import path

from . import views

urlpatterns = [
    path("", views.applications_collection, name="applications-collection"),
    path("<uuid:application_id>/", views.application_detail, name="application-detail"),
]
