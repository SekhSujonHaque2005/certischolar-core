from django.urls import path

from . import sources

urlpatterns = [
    path("", sources.source_collection, name="source-collection"),
    path("<uuid:source_id>/", sources.source_detail, name="source-detail"),
    path("<uuid:source_id>/transition/", sources.source_transition, name="source-transition"),
    path("<uuid:source_id>/snapshots/", sources.source_snapshots, name="source-snapshots"),
    path("<uuid:source_id>/snapshots/<uuid:snapshot_id>/", sources.source_snapshot, name="source-snapshot"),
]
