from django.urls import path

from . import support

urlpatterns = [
    path("preferences/", support.preferences, name="support-preferences"),
    path("guidance/", support.guidance, name="support-guidance"),
    path("tasks/", support.tasks, name="support-tasks"),
    path("cases/", support.cases, name="support-cases"),
    path("cases/<uuid:case_id>/", support.case_detail, name="support-case"),
]
