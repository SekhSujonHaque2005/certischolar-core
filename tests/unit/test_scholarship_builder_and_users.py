import json
from datetime import timedelta

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import OnboardingVerification, Role, User
from apps.institutions.models import AcademicCycle, Institution
from apps.schemes.models import ScholarshipScheme
from services.ai_client import draft_text_with_ai

SECRET = "jwt-test-secret-builder"

VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _bearer(user: User) -> dict:
    return {"HTTP_AUTHORIZATION": f"Bearer {encode_hs256_jwt(user, SECRET, acr=user.last_oidc_acr)}"}


@pytest.fixture
def tenant_and_admins():
    tenant, _ = Institution.objects.update_or_create(
        id="lpu-main",
        defaults={"name": "Lovely Professional University", "active": True, "sandbox_only": False},
    )
    today = timezone.localdate()
    AcademicCycle.objects.update_or_create(
        institution=tenant,
        code="2026-27",
        defaults={"starts_on": today - timedelta(days=30), "ends_on": today + timedelta(days=365)},
    )
    author = User.objects.create_user(
        email="author.admin@lpu.in",
        full_name="Author Admin",
        role=Role.ADMIN,
        is_staff=True,
        is_superuser=True,
        email_verified=True,
        last_oidc_acr="cs-loa2",
    )
    approver = User.objects.create_user(
        email="approver.admin@lpu.in",
        full_name="Approver Admin",
        role=Role.ADMIN,
        is_staff=True,
        is_superuser=True,
        email_verified=True,
        last_oidc_acr="cs-loa2",
    )
    return tenant, author, approver, today


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET=SECRET, OIDC_REQUIRED_ACR="cs-loa2", REQUIRE_APPROVED_SCHEME_POLICY=False)
def test_scheme_media_rich_scheme_builder_and_student_custom_docs(client, tenant_and_admins):
    tenant, author, approver, today = tenant_and_admins
    student = User.objects.create_user(
        email="scholar.builder@lpu.in",
        full_name="Riya Verma",
        reg_id="12208801",
        role=Role.STUDENT,
        email_verified=True,
        last_oidc_acr="cs-loa2",
    )
    OnboardingVerification.objects.create(
        user=student,
        status=OnboardingVerification.Status.VERIFIED,
        kyc_status=OnboardingVerification.KycStatus.APPROVED,
    )

    forbidden_upload = client.post(
        "/api/v1/schemes/media/",
        data={"file": SimpleUploadedFile("banner.png", VALID_PNG, content_type="image/png")},
        **_bearer(student),
    )
    assert forbidden_upload.status_code == 403

    bad_file = client.post(
        "/api/v1/schemes/media/",
        data={"file": SimpleUploadedFile("bad.txt", b"not-an-image", content_type="text/plain")},
        **_bearer(author),
    )
    assert bad_file.status_code == 400

    uploaded = client.post(
        "/api/v1/schemes/media/",
        data={"file": SimpleUploadedFile("hero-banner.png", VALID_PNG, content_type="image/png")},
        **_bearer(author),
    )
    assert uploaded.status_code == 201
    media_payload = uploaded.json()
    assert media_payload["imageUrl"].startswith("/api/v1/schemes/media/")
    served = client.get(media_payload["imageUrl"])
    assert served.status_code == 200
    assert served["Content-Type"] == "image/png"

    definition = {
        "title": "LPU Innovation & Research Grant 2026",
        "publisher": "LPU Research Cell",
        "publisher_type": "University",
        "trust_label": "Institutional verified scholarship",
        "category": "Innovation",
        "education_level": "Undergraduate",
        "location": "Phagwara, Punjab",
        "benefit_summary": "50% tuition support + research stipend",
        "benefit_percentage": "50.00",
        "min_percentage": "80.00",
        "max_annual_income": 600000,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "description": "Supports student innovators with prototypes or published research papers.",
        "academic_cycle": "2026-27",
        "quota_seats": 40,
        "deadline": (today + timedelta(days=45)).isoformat(),
        "is_active": True,
        "image_url": media_payload["imageUrl"],
        "disbursement_schedule": "Per Semester",
        "is_renewable": True,
        "contact_email": "scholarships@lpu.in",
        "tags": ["innovation", "stem", "renewable"],
        "selection_stages": ["Initial Screening", "Faculty Jury Pitch", "Final Committee"],
        "target_audience": ["B.Tech CSE", "M.Sc Physics", "Design Innovators"],
        "min_documents_required": 1,
        "required_documents": [
            {
                "doc_type": "BONAFIDE_CERTIFICATE",
                "label": "Current Bonafide Certificate",
                "required": True,
                "reason": "Confirms full-time enrollment in the 2026-27 academic session.",
            },
            {
                "doc_type": "OTHER_DOCUMENT",
                "custom_label": "Prototype Abstract",
                "label": "Prototype Abstract",
                "required": False,
                "reason": "Helps reviewers evaluate project feasibility before pitch rounds.",
            },
        ],
        "custom_steps": [
            {
                "id": "step_project",
                "title": "Project Summary",
                "description": "Tell reviewers about your innovation.",
                "optional": False,
                "fields": [
                    {"key": "project_title", "label": "Project Title", "type": "text", "required": True},
                    {"key": "team_size", "label": "Team Size", "type": "number", "required": False},
                ],
            }
        ],
    }
    proposed = client.post(
        "/api/v1/admin/scheme-changes/",
        data=json.dumps({
            "scheme_code": "lpu-innovate-2026",
            "effective_on": today.isoformat(),
            "definition": definition,
        }),
        content_type="application/json",
        **_bearer(author),
    )
    assert proposed.status_code == 201, proposed.content
    change = proposed.json()
    change_id = change["id"]

    # Fetch ETag and approve + apply
    detail = client.get(f"/api/v1/admin/scheme-changes/{change_id}/", **_bearer(approver))
    etag = detail.headers["ETag"]
    approved = client.post(
        f"/api/v1/admin/scheme-changes/{change_id}/transition/",
        data=json.dumps({"action": "APPROVE", "reason": "Verified guidelines."}),
        content_type="application/json",
        HTTP_IF_MATCH=etag,
        **_bearer(approver),
    )
    assert approved.status_code == 200
    applied = client.post(
        f"/api/v1/admin/scheme-changes/{change_id}/transition/",
        data=json.dumps({"action": "APPLY", "reason": "Publish live for pilot."}),
        content_type="application/json",
        HTTP_IF_MATCH=approved.headers["ETag"],
        **_bearer(approver),
    )
    assert applied.status_code == 200

    public_scheme = client.get("/api/v1/schemes/lpu-innovate-2026/")
    assert public_scheme.status_code == 200
    body = public_scheme.json()
    assert body["imageUrl"] == media_payload["imageUrl"]
    assert body["isRenewable"] is True
    assert body["disbursementSchedule"] == "Per Semester"
    assert len(body["requiredDocuments"]) == 2
    assert len(body["customSteps"]) == 1

    # Student creates application with custom_responses and tries submit before required doc -> 400
    app_resp = client.post(
        "/api/v1/applications/",
        data=json.dumps({
            "scheme_code": "lpu-innovate-2026",
            "declared_percentage": 89.2,
            "declared_annual_income": 180000,
            "custom_responses": {"project_title": "Solar Microgrid Kit"},
            "submit": False,
        }),
        content_type="application/json",
        **_bearer(student),
    )
    assert app_resp.status_code == 201
    app_id = app_resp.json()["id"]
    assert app_resp.json()["customResponses"]["project_title"] == "Solar Microgrid Kit"

    blocked_submit = client.post(
        f"/api/v1/applications/{app_id}/submit/",
        data="{}",
        content_type="application/json",
        HTTP_IF_MATCH=app_resp.headers["ETag"],
        **_bearer(student),
    )
    assert blocked_submit.status_code == 400

    # Upload BONAFIDE_CERTIFICATE + custom-labeled OTHER_DOCUMENT without false type mismatch
    doc1 = client.post(
        "/api/v1/documents/upload/",
        data={
            "application_id": app_id,
            "doc_type": "BONAFIDE_CERTIFICATE",
            "file": SimpleUploadedFile(
                "bonafide.pdf",
                b"%PDF-1.4\nBonafide Certificate Student Regular Enrollment Reg No 12208801\n",
                content_type="application/pdf",
            ),
        },
        **_bearer(student),
    )
    assert doc1.status_code == 202

    doc2 = client.post(
        "/api/v1/documents/upload/",
        data={
            "application_id": app_id,
            "doc_type": "OTHER_DOCUMENT",
            "custom_label": "Prototype Abstract",
            "file": SimpleUploadedFile(
                "abstract.pdf",
                b"%PDF-1.4\nSolar Microgrid Prototype Architecture Abstract\n",
                content_type="application/pdf",
            ),
        },
        **_bearer(student),
    )
    assert doc2.status_code == 202
    assert doc2.json()["document"]["customLabel"] == "Prototype Abstract"

    # Refresh application & submit cleanly now
    refreshed = client.get(f"/api/v1/applications/{app_id}/", **_bearer(student))
    submitted = client.post(
        f"/api/v1/applications/{app_id}/submit/",
        data="{}",
        content_type="application/json",
        HTTP_IF_MATCH=refreshed.headers["ETag"],
        **_bearer(student),
    )
    assert submitted.status_code == 200
    assert submitted.json()["status"] in {
        "SUBMITTED", "PROCESSING", "UNDER_REVIEW", "ELIGIBILITY_PENDING", "DOCUMENTS_PENDING",
    }


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET=SECRET, OIDC_REQUIRED_ACR="cs-loa2")
def test_admin_full_control_users_directory(client, tenant_and_admins):
    tenant, admin, _, _ = tenant_and_admins
    perm = Permission.objects.get(codename="manage_staff")
    admin.user_permissions.add(perm)

    created = client.post(
        "/api/v1/admin/users/",
        data=json.dumps({
            "email": "new.student@lpu.in",
            "full_name": "Karan Gill",
            "reg_id": "12204455",
            "role": "student",
            "password": "StrongUserPass!2026",
            "department": "Computer Science",
            "verification_status": "verified",
        }),
        content_type="application/json",
        **_bearer(admin),
    )
    assert created.status_code == 201, created.content
    user_payload = created.json()
    uid = user_payload["id"]
    etag = created.headers["ETag"]
    assert user_payload["isVerified"] is True
    assert user_payload["department"] == "Computer Science"

    listing = client.get("/api/v1/admin/users/?search=Karan", **_bearer(admin))
    assert listing.status_code == 200
    assert listing.json()["count"] == 1
    assert listing.json()["summary"]["totalStudents"] >= 1

    # Suspend user + change department + promote role
    patched = client.patch(
        f"/api/v1/admin/users/{uid}/",
        data=json.dumps({
            "active": False,
            "department": "AI & Data Science",
            "reason": "Temporary compliance check",
        }),
        content_type="application/json",
        HTTP_IF_MATCH=etag,
        **_bearer(admin),
    )
    assert patched.status_code == 200
    assert patched.json()["active"] is False
    assert patched.json()["department"] == "AI & Data Science"

    # Prevent self-suspend
    self_detail = client.get(f"/api/v1/admin/users/{admin.pk}/", **_bearer(admin))
    self_suspend = client.patch(
        f"/api/v1/admin/users/{admin.pk}/",
        data=json.dumps({"active": False}),
        content_type="application/json",
        HTTP_IF_MATCH=self_detail.headers["ETag"],
        **_bearer(admin),
    )
    assert self_suspend.status_code == 409

    # Reset user password
    pw_reset = client.post(
        f"/api/v1/admin/users/{uid}/password/",
        data=json.dumps({
            "new_password": "RotatedUserPass!2026",
            "revoke_sessions": True,
            "reason": "Admin reset test",
        }),
        content_type="application/json",
        HTTP_IF_MATCH=patched.headers["ETag"],
        **_bearer(admin),
    )
    assert pw_reset.status_code == 200
    target = User.objects.get(pk=uid)
    assert target.check_password("RotatedUserPass!2026")


def test_ai_client_supports_new_scheme_builder_tasks():
    reason_out = draft_text_with_ai(
        task="document_requirement_reason",
        context={"doc_type": "BONAFIDE_CERTIFICATE", "scheme_title": "LPU Innovation Grant"},
    )
    assert reason_out["text"]
    audience_out = draft_text_with_ai(
        task="scheme_audience",
        context={"scheme_title": "LPU Innovation Grant", "category": "STEM"},
    )
    assert audience_out["text"]
    step_out = draft_text_with_ai(
        task="custom_step_prompt",
        context={"step_title": "Innovation Pitch"},
    )
    assert step_out["text"]
