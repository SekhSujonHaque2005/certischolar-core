import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings

from apps.committees.models import CommitteeVote, ScholarPassport
from apps.documents.models import Application, ApplicationStatus, DocumentType, ExtractedField
from apps.evaluations.models import EvaluationRecord
from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import Role, User


def _bearer(user: User, secret: str = "jwt-test-secret") -> dict:
    return {"HTTP_AUTHORIZATION": f"Bearer {encode_hs256_jwt(user, secret)}"}


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET="jwt-test-secret")
def test_end_to_end_application_review_and_committee_quorum(client):
    call_command("seed_schemes")

    student = User.objects.create_user(
        email="scholar@lpu.in", full_name="Riya Verma", reg_id="12204001", role=Role.STUDENT, password="Pass!2026"
    )
    reviewer = User.objects.create_user(
        email="verifier@lpu.in",
        full_name="Officer Rao",
        role=Role.REVIEWER,
        password=None,
        last_oidc_acr="cs-loa2",
    )
    dean1 = User.objects.create_user(
        email="dean1@lpu.in",
        full_name="Dean One",
        role=Role.COMMITTEE,
        password=None,
        last_oidc_acr="cs-loa2",
    )
    dean2 = User.objects.create_user(
        email="dean2@lpu.in",
        full_name="Dean Two",
        role=Role.COMMITTEE,
        password=None,
        last_oidc_acr="cs-loa2",
    )

    # Unauthenticated request is rejected.
    assert client.get("/api/v1/applications/").status_code == 401

    # 1. Student starts and submits EWS application -> missing income certificate flags REVIEW_REQUIRED.
    create_res = client.post(
        "/api/v1/applications/",
        data=json.dumps(
            {
                "scheme_code": "lpu-ews-2026",
                "declared_percentage": "78.5",
                "declared_annual_income": 180000,
                "submit": True,
            }
        ),
        content_type="application/json",
        **_bearer(student),
    )
    assert create_res.status_code == 201
    app_data = create_res.json()
    app_id = app_data["id"]
    assert app_data["ruleEngineResult"] == "REVIEW_REQUIRED"

    # Student cannot access reviewer queue.
    assert client.get("/api/v1/reviewer/cases/", **_bearer(student)).status_code == 403

    # 2. Student uploads income certificate PDF.
    pdf = SimpleUploadedFile("income-cert.pdf", b"%PDF-1.4 fake cert bytes", content_type="application/pdf")
    upload_res = client.post(
        "/api/v1/documents/upload/",
        {"application_id": app_id, "doc_type": DocumentType.INCOME_CERTIFICATE, "file": pdf},
        **_bearer(student),
    )
    assert upload_res.status_code == 202
    assert upload_res.json()["applicationStatus"] == ApplicationStatus.UNDER_REVIEW

    # 3. Reviewer corrects annual_income field -> rule engine upgrades to ELIGIBLE.
    income_field = ExtractedField.objects.get(
        document__application_id=app_id, field_name="annual_income"
    )
    correct_res = client.post(
        f"/api/v1/reviewer/fields/{income_field.id}/correct/",
        data=json.dumps(
            {"corrected_value": "180000", "rationale": "Verified from Tehsildar seal on page 1."}
        ),
        content_type="application/json",
        **_bearer(reviewer),
    )
    assert correct_res.status_code == 200
    assert correct_res.json()["ruleEngineResult"] == "ELIGIBLE"

    # Reviewer forwards to Committee.
    fwd = client.post(
        f"/api/v1/reviewer/cases/{app_id}/decision/",
        data=json.dumps({"status": "COMMITTEE_REVIEW", "remarks": "All EWS records verified."}),
        content_type="application/json",
        **_bearer(reviewer),
    )
    assert fwd.status_code == 200
    assert fwd.json()["status"] == ApplicationStatus.COMMITTEE_REVIEW

    # 4. Two Committee Members vote APPROVE -> quorum=2 issues ScholarPassport.
    v1 = client.post(
        f"/api/v1/committee/cases/{app_id}/vote/",
        data=json.dumps({"decision": "APPROVE", "remarks": "Eligible under EWS."}),
        content_type="application/json",
        **_bearer(dean1),
    )
    assert v1.status_code == 200
    assert v1.json()["status"] == ApplicationStatus.COMMITTEE_REVIEW

    v2 = client.post(
        f"/api/v1/committee/cases/{app_id}/vote/",
        data=json.dumps({"decision": "APPROVE", "remarks": "Concurred."}),
        content_type="application/json",
        **_bearer(dean2),
    )
    assert v2.status_code == 200
    assert v2.json()["status"] == ApplicationStatus.FINAL_AWARDED
    assert v2.json()["scholarPassport"]["passportCode"].startswith("CS-PASS-")

    # 5. Student retrieves issued ScholarPassport.
    passports = client.get("/api/v1/committee/passports/", **_bearer(student))
    assert passports.status_code == 200
    assert passports.json()["count"] == 1
    assert EvaluationRecord.objects.filter(application_id=app_id).count() == 3
    assert CommitteeVote.objects.filter(application_id=app_id).count() == 2
    assert ScholarPassport.objects.filter(application_id=app_id).count() == 1

    # 6. Analytics overview reports live aggregates for committee/admin.
    analytics = client.get("/api/v1/analytics/overview/", **_bearer(dean1))
    assert analytics.status_code == 200
    assert analytics.json()["passportsIssuedCount"] == 1
    assert analytics.json()["activeSchemesCount"] == 6


@pytest.mark.django_db
def test_workflow_admin_views_render(client):
    admin_user = User.objects.create_superuser(
        email="workflow-admin@lpu.in", full_name="Workflow Admin", password="AdminPassword!2026"
    )
    client.force_login(admin_user)
    for url in [
        "/admin/documents/application/",
        "/admin/documents/document/",
        "/admin/documents/extractedfield/",
        "/admin/evaluations/evaluationrecord/",
        "/admin/committees/committeevote/",
        "/admin/committees/scholarpassport/",
    ]:
        assert client.get(url).status_code == 200
