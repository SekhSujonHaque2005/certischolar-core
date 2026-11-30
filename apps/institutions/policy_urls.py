from django.urls import path

from . import policy_content as views

urlpatterns = [
    path("circulars/", views.circular_collection, name="policy-circulars"),
    path("circulars/<uuid:circular_id>/", views.circular_detail, name="policy-circular"),
    path("circulars/<uuid:circular_id>/transition/", views.circular_transition, name="policy-circular-transition"),
    path("circulars/<uuid:circular_id>/draft-suggestions/", views.draft_suggestions, name="policy-draft-suggestions"),
    path("circulars/<uuid:circular_id>/translations/", views.translations, name="policy-translations"),
    path("circulars/<uuid:circular_id>/translations/<uuid:translation_id>/", views.translation_detail,
         name="policy-translation"),
]
