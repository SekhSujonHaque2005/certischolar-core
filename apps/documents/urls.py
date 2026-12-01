from django.urls import path
from apps.committees.awards import milestones, offer, renewals, review_renewal
from apps.committees.appeals import application_appeal, resolve_appeal
from apps.committees.views import decision_context
from apps.evaluations.views import application_evaluations, reproduce_evaluation

from . import escalations, uploads, views

urlpatterns = [
    path("<uuid:application_id>/review-escalations/", escalations.application_escalations, name="application-review-escalations"),
    path("<uuid:application_id>/review-escalations/<uuid:escalation_id>/resolution/", escalations.resolve_escalation,
         name="application-review-escalation-resolution"),
    path("<uuid:application_id>/award/offer/", offer, name="application-award-offer"),
    path("<uuid:application_id>/award/renewals/", renewals, name="application-award-renewals"),
    path("<uuid:application_id>/award/renewals/<uuid:renewal_id>/review/", review_renewal, name="application-award-renewal-review"),
    path("<uuid:application_id>/award/milestones/", milestones, name="application-award-milestones"),
    path("<uuid:application_id>/documents/", uploads.document_history, name="application-document-history"),
    path("<uuid:application_id>/uploads/", uploads.begin_upload, name="application-start-upload"),
    path("<uuid:application_id>/uploads/<uuid:upload_id>/", uploads.upload_session, name="application-upload-session"),
    path("<uuid:application_id>/uploads/<uuid:upload_id>/chunks/<int:offset>/", uploads.put_chunk, name="application-upload-chunk"),
    path("<uuid:application_id>/uploads/<uuid:upload_id>/complete/", uploads.finalize_upload, name="application-upload-completion"),
    path("<uuid:application_id>/evaluations/", application_evaluations, name="application-evaluations"),
    path("<uuid:application_id>/decision-context/", decision_context, name="application-decision-context"),
    path("<uuid:application_id>/appeal/", application_appeal, name="application-appeal"),
    path("<uuid:application_id>/appeal/resolution/", resolve_appeal, name="application-appeal-resolution"),
    path("<uuid:application_id>/evaluations/<uuid:evaluation_id>/reproduction/", reproduce_evaluation,
         name="application-evaluation-reproduction"),
    path("", views.applications_collection, name="applications-collection"),
    path("<uuid:application_id>/", views.application_detail, name="application-detail"),
    path("<uuid:application_id>/submit/", views.submit_application, name="application-submit"),
    path("<uuid:application_id>/withdraw/", views.withdraw_application, name="application-withdraw"),
    path("<uuid:application_id>/assignment/", views.assign_application, name="application-assignment"),
    path("<uuid:application_id>/messages/", views.application_messages, name="application-messages"),
    path("<uuid:application_id>/audit/", views.application_audit, name="application-audit"),
]
