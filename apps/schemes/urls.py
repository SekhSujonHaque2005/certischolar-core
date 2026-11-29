from django.urls import path

from . import views

urlpatterns = [
    path("", views.list_schemes, name="schemes-list"),
    path("<slug:code>/", views.scheme_detail, name="scheme-detail"),
]
