from django.urls import path

from . import views

urlpatterns = [
    path("overview/", views.platform_overview, name="analytics-overview"),
]
