import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from apps.documents.models import Application
from apps.evaluations.models import SchemePolicy
from apps.identity.models import OnboardingVerification, User
from apps.marketplace.models import DonorTrust, OpportunityVersion, PublisherAgency
from apps.schemes.models import ScholarshipScheme


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_seed_lpu_pilot_works_in_production_and_shows_with_include_demo_false(client):
    call_command("seed_lpu_pilot")
    call_command("seed_lpu_pilot")

    assert DonorTrust.objects.filter(is_verified=True).count() == 2
    assert ScholarshipScheme.objects.filter(institution_id="lpu-main", is_active=True).count() == 6

    res = client.get("/api/v1/schemes/?open_only=true&include_demo=false")
    assert res.status_code == 200
    payload = res.json()
    assert payload["count"] == 6
    image_urls = [item["imageUrl"] for item in payload["results"]]
    assert all(image_urls)
    assert len(set(image_urls)) == 6

    ScholarshipScheme.objects.filter(code="lpu-ews-aid-2027").update(image_url="", required_documents=[], min_documents_required=0)
    call_command("seed_lpu_pilot", if_empty=True)
    refreshed = ScholarshipScheme.objects.get(code="lpu-ews-aid-2027")
    assert refreshed.image_url == "/images/card-design.jpg"
    assert len(refreshed.required_documents) >= 2
    assert refreshed.min_documents_required == 2
    for item in payload["results"]:
        assert item["requiredDocuments"]
        assert item["minDocumentsRequired"] >= 1


@pytest.mark.django_db
def test_seed_lpu_pilot_with_accounts_and_password_guard():
    with pytest.raises(CommandError):
        call_command("seed_lpu_pilot", with_accounts=True, password="short")

    call_command("seed_lpu_pilot", with_accounts=True, password="PilotSeed#2027Strong")
    assert User.objects.filter(tenant_id="lpu-main").count() == 7
    assert SchemePolicy.objects.filter(tenant_id="lpu-main", status=SchemePolicy.Status.PUBLISHED).count() == 6
    assert OnboardingVerification.objects.filter(user__tenant_id="lpu-main", status=OnboardingVerification.Status.VERIFIED).count() == 7
    assert PublisherAgency.objects.filter(status=PublisherAgency.Status.VERIFIED).count() == 1
    assert OpportunityVersion.objects.filter(status=OpportunityVersion.Status.PUBLISHED).count() == 1
    assert Application.objects.count() == 2
