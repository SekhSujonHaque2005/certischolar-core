from django.urls import path

from . import views

urlpatterns = [
    path("job/<uuid:outbox_id>/status/", views.job_status, name="notify-job-status"),
    path("secret/<uuid:outbox_id>/", views.hydrate_secret, name="notify-hydrate-secret"),
    path("recover/<uuid:outbox_id>/", views.recover_payload, name="notify-recover-payload"),
    path("outbox/replay/", views.trigger_outbox_replay, name="notify-outbox-replay"),
]
