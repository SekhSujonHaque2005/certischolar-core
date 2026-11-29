from django.urls import path

from . import views

urlpatterns = [
    path("trusts/", views.list_trusts, name="marketplace-trusts"),
    path("pledges/", views.list_pledges, name="marketplace-pledges"),
]
