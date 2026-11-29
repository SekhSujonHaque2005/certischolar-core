from django.urls import path

from . import views

urlpatterns = [
    path("cases/", views.committee_cases, name="committee-cases"),
    path("cases/<uuid:application_id>/vote/", views.record_committee_vote, name="committee-vote"),
    path("passports/", views.list_passports, name="committee-passports"),
]
