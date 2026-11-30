import pytest
from django.core.management import call_command
from django.test import override_settings

from apps.identity.models import User
from apps.marketplace.models import DonorTrust, GrantPledge
from apps.schemes.demo import CANONICAL_SCHEMES
from apps.schemes.models import ScholarshipScheme


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_seed_schemes_is_idempotent_and_api_filters_work(client):
    call_command("seed_schemes")
    call_command("seed_schemes")

    assert DonorTrust.objects.count() == 2
    assert ScholarshipScheme.objects.count() == 6
    assert ScholarshipScheme.objects.filter(institution_id="lpu-main").count() == 6
    assert GrantPledge.objects.count() == 5

    res = client.get("/api/v1/schemes/?category=Technology&open_only=false")
    assert res.status_code == 200
    payload = res.json()
    assert payload["count"] == 1
    assert payload["results"][0]["code"] == "lpu-nest-2026"

    detail = client.get("/api/v1/schemes/lpu-ews-2026/")
    assert detail.status_code == 200
    assert detail.json()["requiresIncomeCert"] is True
    public_only = client.get("/api/v1/schemes/?open_only=false&include_demo=false")
    assert public_only.status_code == 200
    assert public_only.json()["count"] == 0
    assert client.get("/api/v1/schemes/lpu-ews-2026/?include_demo=false").status_code == 404
    for sample in CANONICAL_SCHEMES:
        ScholarshipScheme.objects.filter(code=sample["code"]).update(trust_label=sample["trust_label"])
    assert client.get("/api/v1/schemes/?open_only=false&include_demo=false").json()["count"] == 0

    trusts = client.get("/api/v1/marketplace/trusts/")
    assert trusts.status_code == 200
    assert trusts.json()["count"] == 0
    DonorTrust.objects.filter(slug="lpu-merit-endowment").update(is_verified=True)
    assert client.get("/api/v1/marketplace/trusts/").json()["count"] == 1


@pytest.mark.django_db
def test_schemes_and_marketplace_admin_pages(client):
    call_command("seed_schemes")
    admin_user = User.objects.create_superuser(
        email="schemes-admin@lpu.co.in",
        full_name="Schemes Admin",
        password="AdminPassword!2026",
    )
    client.force_login(admin_user)
    assert client.get("/admin/schemes/scholarshipscheme/").status_code == 200
    assert client.get("/admin/marketplace/donortrust/").status_code == 200
    assert client.get("/admin/marketplace/grantpledge/").status_code == 200
