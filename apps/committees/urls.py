from django.urls import path

from .appeals import appeal_queue
from . import views

urlpatterns = [
    path("appeals/", appeal_queue, name="committee-appeal-queue"),
    path("cases/", views.committee_cases, name="committee-cases"),
    path("cases/<uuid:application_id>/vote/", views.record_committee_vote, name="committee-vote"),
    path("passports/", views.list_passports, name="committee-passports"),
]
