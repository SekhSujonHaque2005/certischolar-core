import pytest
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings

from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import Role, User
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


@pytest.mark.django_db
@override_settings(DEBUG=True, AUTH_JWT_SECRET="test-shortlist-secret", OIDC_REQUIRED_ACR="mfa")
def test_student_scheme_shortlist_toggle_and_role_guard(client):
    call_command("seed_schemes")
    student = User.objects.create_user(
        email="shortlist-student@lpu.co.in",
        full_name="Shortlist Student",
        password="StudentPassword!2026",
        role=Role.STUDENT,
        tenant_id="lpu-main",
    )
    reviewer = User.objects.create_user(
        email="shortlist-reviewer@lpu.co.in",
        full_name="Shortlist Reviewer",
        password="ReviewerPassword!2026",
        role=Role.REVIEWER,
        tenant_id="lpu-main",
    )
    student_headers = {"HTTP_AUTHORIZATION": f"Bearer {encode_hs256_jwt(student, settings.AUTH_JWT_SECRET)}"}
    reviewer_headers = {"HTTP_AUTHORIZATION": f"Bearer {encode_hs256_jwt(reviewer, settings.AUTH_JWT_SECRET, acr='mfa')}"}

    assert client.post("/api/v1/schemes/shortlist/lpu-nest-2026/", **reviewer_headers).status_code == 403

    added = client.post("/api/v1/schemes/shortlist/lpu-nest-2026/", content_type="application/json", data="{}", **student_headers)
    assert added.status_code == 201
    assert added.json() == {"shortlisted": True, "code": "lpu-nest-2026"}

    listed = client.get("/api/v1/schemes/shortlist/", **student_headers)
    assert listed.status_code == 200
    assert listed.json()["count"] == 1
    assert listed.json()["results"][0]["code"] == "lpu-nest-2026"

    ScholarshipScheme.objects.filter(code="lpu-nest-2026").update(is_active=False)
    removed = client.delete("/api/v1/schemes/shortlist/lpu-nest-2026/", **student_headers)
    assert removed.status_code == 200
    assert removed.json() == {"shortlisted": False, "code": "lpu-nest-2026"}
    assert client.get("/api/v1/schemes/shortlist/", **student_headers).json()["count"] == 0
