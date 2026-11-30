from django.urls import path

from . import opportunities, views

urlpatterns = [
    path("opportunities/", opportunities.catalogue, name="marketplace-opportunities"),
    path("catalogue/", opportunities.unified_catalogue, name="marketplace-unified-catalogue"),
    path("opportunities/<uuid:opportunity_id>/", opportunities.catalogue_detail, name="marketplace-opportunity"),
    path("opportunities/<uuid:opportunity_id>/match/", opportunities.compare_opportunity, name="marketplace-opportunity-match"),
    path("opportunities/<uuid:opportunity_id>/complaints/", opportunities.file_complaint, name="marketplace-file-complaint"),
    path("shortlist/", opportunities.shortlist, name="marketplace-shortlist"),
    path("shortlist/<uuid:opportunity_id>/", opportunities.shortlist_entry, name="marketplace-shortlist-entry"),
    path("complaints/", opportunities.complaints, name="marketplace-complaints"),
    path("moderation/listings/", opportunities.moderation_queue, name="marketplace-moderation-queue"),
    path("moderation/complaints/<uuid:complaint_id>/", opportunities.complaint_review, name="marketplace-complaint-review"),
    path("trusts/", views.list_trusts, name="marketplace-trusts"),
    path("pledges/", views.list_pledges, name="marketplace-pledges"),
]
