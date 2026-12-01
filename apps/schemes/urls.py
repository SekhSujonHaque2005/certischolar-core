from django.urls import path
from apps.evaluations import views as policy_views

from . import views

urlpatterns = [
    path("<slug:code>/policies/", policy_views.scheme_policies, name="scheme-policies"),
    path("<slug:code>/policies/<uuid:policy_id>/", policy_views.scheme_policy, name="scheme-policy"),
    path("<slug:code>/policies/<uuid:policy_id>/simulations/", policy_views.policy_simulations, name="policy-simulations"),
    path("<slug:code>/policies/<uuid:policy_id>/simulations/<uuid:simulation_id>/",
         policy_views.policy_simulation_detail, name="policy-simulation-detail"),
    path("<slug:code>/policies/<uuid:policy_id>/transition/", policy_views.policy_transition, name="policy-transition"),
    path("<slug:code>/policies/<uuid:policy_id>/ranking/", policy_views.policy_ranking, name="policy-ranking"),
    path("<slug:code>/policies/<uuid:policy_id>/ranking/entries/", policy_views.policy_ranking_entries, name="policy-ranking-entries"),
    path("media/", views.upload_scheme_media, name="schemes-media-upload"),
    path("media/<uuid:media_id>/", views.scheme_media_detail, name="schemes-media-detail"),
    path("match/", views.match_schemes, name="schemes-match"),
    path("shortlist/", views.shortlist_collection, name="schemes-shortlist"),
    path("shortlist/<slug:code>/", views.shortlist_item, name="schemes-shortlist-item"),
    path("", views.list_schemes, name="schemes-list"),
    path("<slug:code>/", views.scheme_detail, name="scheme-detail"),
]
