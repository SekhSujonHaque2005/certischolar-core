from django.urls import path

from . import agencies, agency_evidence, opportunities

urlpatterns = [
    path("overview/", agencies.agency_overview, name="agency-overview"),
    path("", agencies.agency_collection, name="agency-collection"),
    path("<uuid:agency_id>/", agencies.agency_detail, name="agency-detail"),
    path("<uuid:agency_id>/transition/", agencies.agency_transition, name="agency-transition"),
    path("<uuid:agency_id>/evidence/", agency_evidence.agency_evidence, name="agency-evidence"),
    path("<uuid:agency_id>/evidence/<uuid:evidence_id>/content/", agency_evidence.agency_evidence_download,
         name="agency-evidence-content"),
    path("<uuid:agency_id>/listings/", opportunities.agency_listings, name="agency-listings"),
    path("listings/<uuid:opportunity_id>/versions/", opportunities.listing_versions, name="agency-listing-versions"),
    path("listings/<uuid:opportunity_id>/versions/<uuid:version_id>/", opportunities.listing_version, name="agency-listing-version"),
    path("listings/<uuid:opportunity_id>/versions/<uuid:version_id>/transition/",
         opportunities.listing_transition, name="agency-listing-transition"),
]
