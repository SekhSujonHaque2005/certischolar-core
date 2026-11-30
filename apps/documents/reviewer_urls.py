from django.urls import path

from . import views

urlpatterns = [
    path("cases/", views.reviewer_queue, name="reviewer-queue"),
    path("cases/<uuid:application_id>/", views.reviewer_case_detail, name="reviewer-case-detail"),
    path("cases/<uuid:application_id>/decision/", views.reviewer_case_decision, name="reviewer-case-decision"),
    path("fields/<uuid:field_id>/correct/", views.correct_extracted_field, name="reviewer-field-correct"),
    path("documents/<uuid:document_id>/fields/", views.add_manual_field, name="reviewer-record-evidence"),
]
