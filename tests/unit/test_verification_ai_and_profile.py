import json
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import OnboardingVerification, Role, User
from apps.institutions.models import Institution, StaffInvitation
from apps.notifications.models import InboxNotification
from apps.schemes.models import ScholarshipScheme

SECRET = "jwt-test-secret"


def _bearer(user: User) -> dict:
    return {"HTTP_AUTHORIZATION": f"Bearer {encode_hs256_jwt(user, SECRET, acr=user.last_oidc_acr)}"}


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET=SECRET, OIDC_REQUIRED_ACR="cs-loa2", REQUIRE_APPROVED_SCHEME_POLICY=False)
def test_onboarding_verification_gate_ocr_and_admin_approval(client):
    call_command("seed_schemes")
    Institution.objects.update_or_create(id="lpu-main", defaults={"name": "LPU", "active": True, "sandbox_only": False})
    ScholarshipScheme.objects.filter(code="lpu-ews-2026").update(deadline=timezone.localdate() + timedelta(days=10))

    admin = User.objects.create_user(
        email="admin.verify@lpu.in", full_name="Admin Officer", role=Role.ADMIN,
        is_staff=True, is_superuser=True, last_oidc_acr="cs-loa2",
    )
    student = User.objects.create_user(
        email="new.student@lpu.in", full_name="Ananya Sharma", reg_id="12209999",
        role=Role.STUDENT, password="StrongPass!123",
    )
    OnboardingVerification.objects.create(
        user=student,
        status=OnboardingVerification.Status.PENDING,
        kyc_status=OnboardingVerification.KycStatus.UNVERIFIED,
    )

    blocked = client.post(
        "/api/v1/applications/",
        data=json.dumps({"scheme_code": "lpu-ews-2026", "declared_percentage": 88.5, "declared_annual_income": 150000, "submit": True}),
        content_type="application/json",
        **_bearer(student),
    )
    assert blocked.status_code == 403
    assert blocked.json()["code"] == "onboarding_verification_required"

    pdf_bytes = b"%PDF-1.4\nName: Ananya Sharma\nPercentage: 88.5%\nAnnual Income: 150000\n"
    upload = client.post(
        "/api/v1/account/onboarding/",
        data={
            "document_type": "STUDENT_ID",
            "declared_data": json.dumps({"fullName": "Ananya Sharma", "percentage": 88.5, "annualIncome": 150000}),
            "file": SimpleUploadedFile("id_card.pdf", pdf_bytes, content_type="application/pdf"),
        },
        **_bearer(student),
    )
    assert upload.status_code == 201
    assert upload.json()["status"] == "under_review"
    assert upload.json()["canUpload"] is False
    assert upload.json()["riskScore"] >= 0

    # Student cannot re-upload once submitted without Admin granting re-upload access
    blocked_reupload = client.post(
        "/api/v1/account/onboarding/",
        data={
            "document_type": "STUDENT_ID",
            "declared_data": json.dumps({"fullName": "Ananya Sharma", "percentage": 88.5, "annualIncome": 150000}),
            "file": SimpleUploadedFile("id_card_2.pdf", pdf_bytes, content_type="application/pdf"),
        },
        **_bearer(student),
    )
    assert blocked_reupload.status_code == 403
    assert blocked_reupload.json()["code"] == "reupload_access_required"

    # Student still cannot apply while under review
    blocked_under_review = client.post(
        "/api/v1/applications/",
        data=json.dumps({"scheme_code": "lpu-ews-2026", "declared_percentage": 88.5, "declared_annual_income": 150000, "submit": True}),
        content_type="application/json",
        **_bearer(student),
    )
    assert blocked_under_review.status_code == 403

    # Admin grants re-upload access -> automatically queues critical re-upload email + unlocks upload
    reupload_grant = client.post(
        f"/api/v1/admin/verifications/{student.pk}/decision/",
        data=json.dumps({"action": "REQUEST_REUPLOAD"}),
        content_type="application/json",
        **_bearer(admin),
    )
    assert reupload_grant.status_code == 200
    assert reupload_grant.json()["onboarding"]["canUpload"] is True
    assert reupload_grant.json()["onboarding"]["reuploadAllowed"] is True
    from apps.notifications.models import EmailOutbox
    assert EmailOutbox.objects.filter(to_email=student.email, template_name="onboarding_reupload").exists()

    # Now student can upload the updated document once
    reupload = client.post(
        "/api/v1/account/onboarding/",
        data={
            "document_type": "STUDENT_ID",
            "declared_data": json.dumps({"fullName": "Ananya Sharma", "percentage": 88.5, "annualIncome": 150000}),
            "file": SimpleUploadedFile("id_card_clear.pdf", pdf_bytes, content_type="application/pdf"),
        },
        **_bearer(student),
    )
    assert reupload.status_code == 201
    assert reupload.json()["canUpload"] is False

    queue = client.get("/api/v1/admin/verifications/?status=under_review", **_bearer(admin))
    assert queue.status_code == 200
    assert any(item["userId"] == str(student.pk) for item in queue.json()["results"])

    decision = client.post(
        f"/api/v1/admin/verifications/{student.pk}/decision/",
        data=json.dumps({"action": "APPROVE", "notes": "Student ID matches OCR record."}),
        content_type="application/json",
        **_bearer(admin),
    )
    assert decision.status_code == 200
    assert decision.json()["onboarding"]["isVerified"] is True
    assert EmailOutbox.objects.filter(to_email=student.email, template_name="onboarding_approved").exists()

    # Verify fallback OCR confidence & risk scores are dynamic (not hardcoded 78% / 8)
    from services.ai_client import _headers, _valid_base_url, local_onboarding_ocr_fallback, score_risk
    assert _valid_base_url("https://huggingface.co/spaces/sujon2005/certischolar-ai/") == "https://sujon2005-certischolar-ai.hf.space"
    with override_settings(AI_SPACE_URL="https://sujon2005-certischolar-ai.hf.space", HF_API_TOKEN="hf_bad", AI_SERVICE_SECRET="sec"):
        hdrs = _headers()
        assert hdrs["X-AI-Service-Secret"] == "sec"
        assert "Authorization" not in hdrs
    with override_settings(AI_SPACE_URL="", GEMINI_API_KEY="", HF_API_TOKEN=""):
        img_ocr = local_onboarding_ocr_fallback(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "image/png", doc_type="STUDENT_ID")
        assert img_ocr["aggregateConfidence"] < 0.5
        offline_clean = score_risk({"claimed_percentage": 88.5, "ocr_confidence": 0.25, "account_age_hours": 1.0})
        assert offline_clean["riskLevel"] == "LOW" and offline_clean["riskScore"] < 30
        low_risk = score_risk({"claimed_percentage": 88.5, "ocr_percentage": 88.5, "ocr_confidence": 0.92, "has_digital_signature": True})
        high_risk = score_risk({"claimed_percentage": 95.0, "ocr_percentage": 62.0, "ocr_confidence": 0.45, "duplicate_checksum": True})
        assert high_risk["riskScore"] > low_risk["riskScore"] + 40

    allowed = client.post(
        "/api/v1/applications/",
        data=json.dumps({"scheme_code": "lpu-ews-2026", "declared_percentage": 88.5, "declared_annual_income": 150000, "submit": True}),
        content_type="application/json",
        **_bearer(student),
    )
    assert allowed.status_code == 201


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET=SECRET, OIDC_REQUIRED_ACR="cs-loa2", CORE_INTERNAL_SECRET="internal-sec")
def test_profile_settings_password_staff_invite_inbox_ai_and_match(client):
    call_command("seed_lpu_pilot", "--with-accounts", "--password", "PilotStrongPass123!")
    student = User.objects.get(email="student.pilot@certischolar.company")
    reviewer = User.objects.get(email="reviewer.pilot@certischolar.company")
    reviewer.last_oidc_acr = "cs-loa2"
    reviewer.save(update_fields=["last_oidc_acr"])
    admin = User.objects.get(email="admin.pilot@certischolar.company")
    admin.last_oidc_acr = "cs-loa2"
    admin.save(update_fields=["last_oidc_acr"])

    assert User.objects.filter(email="approver.pilot@certischolar.company").exists()
    assert User.objects.filter(email="committee2.pilot@certischolar.company").exists()
    assert OnboardingVerification.objects.get(user=student).is_verified is True

    prof_patch = client.patch(
        "/api/v1/account/profile/",
        data=json.dumps({"phone": "+91 9876543210", "city": "Phagwara", "state": "Punjab", "bio": "BTech scholar."}),
        content_type="application/json",
        **_bearer(student),
    )
    assert prof_patch.status_code == 200
    assert prof_patch.json()["profileCompleteness"] >= 80

    png_header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    avatar_res = client.post(
        "/api/v1/account/avatar/",
        data={"file": SimpleUploadedFile("avatar.png", png_header, content_type="image/png")},
        **_bearer(student),
    )
    assert avatar_res.status_code == 200
    assert "/api/v1/account/avatar/" in avatar_res.json()["avatarUrl"]

    settings_res = client.patch(
        "/api/v1/account/settings/",
        data=json.dumps({"locale": "hi", "fontScale": 110, "density": "compact"}),
        content_type="application/json",
        **_bearer(reviewer),
    )
    assert settings_res.status_code == 200
    assert settings_res.json()["locale"] == "hi"

    InboxNotification.objects.create(recipient=reviewer, kind="reviewer_assigned")
    inbox_res = client.get("/api/v1/notifications/inbox/", **_bearer(reviewer))
    assert inbox_res.status_code == 200
    assert inbox_res.json()["count"] >= 1
    assert client.post("/api/v1/notifications/inbox/read-all/", {}, content_type="application/json", **_bearer(reviewer)).status_code == 200

    match_res = client.get("/api/v1/schemes/match/?percentage=90&income=180000", **_bearer(student))
    assert match_res.status_code == 200
    assert match_res.json()["count"] >= 6
    assert "matchScore" in match_res.json()["results"][0]

    ai_res = client.post(
        "/api/v1/ai/assist/",
        data=json.dumps({"task": "profile_bio", "context": {"name": student.full_name, "department": "CSE"}}),
        content_type="application/json",
        **_bearer(student),
    )
    assert ai_res.status_code == 200
    assert ai_res.json()["text"]

    # Admin invite endpoint generates invite_code + queues critical email + supports resend, and accept requires code
    created_inv = client.post(
        "/api/v1/admin/staff-invitations/",
        data=json.dumps({"email": "new.reviewer@lpu.in", "role": "reviewer", "reason": "Pilot verification reviewer"}),
        content_type="application/json",
        **_bearer(admin),
    )
    assert created_inv.status_code == 201
    invite_payload = created_inv.json()
    assert invite_payload["inviteCode"]
    from apps.notifications.models import EmailOutbox
    assert EmailOutbox.objects.filter(to_email="new.reviewer@lpu.in", template_name="staff_invited").exists()

    resent = client.post(
        f"/api/v1/admin/staff-invitations/{invite_payload['id']}/resend/",
        data="{}",
        content_type="application/json",
        **_bearer(admin),
    )
    assert resent.status_code == 200
    assert resent.json()["emailQueued"] is True

    bad_accept = client.post(
        "/internal/v1/auth/accept-invitation",
        data=json.dumps({"email": "new.reviewer@lpu.in", "invite_code": "WRONG999", "name": "Invited Verifier", "password": "VerifierPass!123"}),
        content_type="application/json",
        HTTP_X_INTERNAL_SECRET="internal-sec",
    )
    assert bad_accept.status_code == 403

    accept = client.post(
        "/internal/v1/auth/accept-invitation",
        data=json.dumps({
            "email": "new.reviewer@lpu.in",
            "invite_code": invite_payload["inviteCode"],
            "name": "Invited Verifier",
            "password": "VerifierPass!123",
        }),
        content_type="application/json",
        HTTP_X_INTERNAL_SECRET="internal-sec",
    )
    assert accept.status_code == 201
    assert OnboardingVerification.objects.get(user__email="new.reviewer@lpu.in").status == "pending"

    # Admin can edit seeded scheme with submitted pilot application multiple times with If-Match
    approver = User.objects.get(email="approver.pilot@certischolar.company")
    approver.last_oidc_acr = "cs-loa2"
    approver.save(update_fields=["last_oidc_acr"])
    for round_num in (1, 2):
        managed = client.get("/api/v1/admin/schemes/lpu-nest-merit-2027/", **_bearer(admin))
        assert managed.status_code == 200
        s = managed.json()
        prop = client.post(
            "/api/v1/admin/scheme-changes/",
            data=json.dumps({
                "scheme_code": "lpu-nest-merit-2027",
                "effective_on": timezone.localdate().isoformat(),
                "definition": {
                    "title": f"LPUNEST Academic Merit (Updated #{round_num})",
                    "publisher": s["publisher"],
                    "category": s["category"],
                    "education_level": s["educationLevel"],
                    "location": s["location"],
                    "academic_cycle": s["academicCycle"],
                    "deadline": s["deadline"],
                    "benefit_summary": f"100% Waiver Tier {round_num}",
                    "description": s["description"],
                    "quota_seats": 400 + round_num * 10,
                    "is_active": True,
                    "required_documents": s["requiredDocuments"],
                    "min_documents_required": s["minDocumentsRequired"],
                },
            }),
            content_type="application/json",
            HTTP_IF_MATCH=managed.headers["ETag"],
            **_bearer(admin),
        )
        assert prop.status_code == 201, prop.content
        cid = prop.json()["id"]
        c_det = client.get(f"/api/v1/admin/scheme-changes/{cid}/", **_bearer(approver))
        c_app = client.post(
            f"/api/v1/admin/scheme-changes/{cid}/transition/",
            data=json.dumps({"action": "APPROVE", "reason": "Looks good"}),
            content_type="application/json",
            HTTP_IF_MATCH=c_det.headers["ETag"],
            **_bearer(approver),
        )
        assert c_app.status_code == 200
        c_rel = client.post(
            f"/api/v1/admin/scheme-changes/{cid}/transition/",
            data=json.dumps({"action": "APPLY", "reason": "Apply edit"}),
            content_type="application/json",
            HTTP_IF_MATCH=c_app.headers["ETag"],
            **_bearer(approver),
        )
        assert c_rel.status_code == 200, c_rel.content

    agency_user = User.objects.get(email="agency.pilot@certischolar.company")
    ag_overview = client.get("/api/v1/agencies/overview/", **_bearer(agency_user))
    assert ag_overview.status_code == 200
    assert ag_overview.json()["agenciesCount"] == 1
    assert ag_overview.json()["publishedCount"] == 1


@pytest.mark.django_db
@override_settings(
    AUTH_JWT_SECRET=SECRET,
    AI_SPACE_URL="https://invalid.ai.test",
    GROQ_API_KEY="bad\nkey",
    GEMINI_API_KEY="bad\nkey",
    HF_API_TOKEN="bad\nkey",
)
def test_ai_assist_never_raises_500_on_provider_failures(client, monkeypatch):
    import http.client
    from urllib import request as urlrequest

    call_command("seed_lpu_pilot", with_accounts=True, password="PilotSeed#2027Strong")
    student = User.objects.get(email="student.pilot@certischolar.company")

    def boom(*args, **kwargs):
        raise http.client.RemoteDisconnected("upstream closed")

    monkeypatch.setattr(urlrequest, "urlopen", boom)
    res = client.post(
        "/api/v1/ai/assist/",
        data=json.dumps({"task": "profile_bio", "context": {"name": student.full_name}}),
        content_type="application/json",
        **_bearer(student),
    )
    assert res.status_code == 200
    assert res.json()["provider"] == "deterministic-template"
    assert res.json()["text"]


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET=SECRET, OIDC_REQUIRED_ACR="cs-loa2", ONBOARDING_VERIFICATION_REQUIRED=True)
def test_unverified_roles_blocked_before_operations(client):
    call_command("seed_lpu_pilot", with_accounts=True, password="PilotSeed#2027Strong")
    student = User.objects.get(email="student.pilot@certischolar.company")
    reviewer = User.objects.get(email="reviewer.pilot@certischolar.company")
    committee = User.objects.get(email="committee.pilot@certischolar.company")
    agency = User.objects.get(email="agency.pilot@certischolar.company")
    User.objects.filter(pk__in=[reviewer.pk, committee.pk]).update(last_oidc_acr="cs-loa2")
    reviewer.refresh_from_db()
    committee.refresh_from_db()
    for u in (student, reviewer, committee, agency):
        OnboardingVerification.objects.filter(user=u).update(
            status=OnboardingVerification.Status.PENDING,
            kyc_status=OnboardingVerification.KycStatus.UNVERIFIED,
        )

    res_student = client.post(
        "/api/v1/applications/",
        data=json.dumps({"scheme_code": "lpu-sports-grant-2027", "submit": False}),
        content_type="application/json",
        **_bearer(student),
    )
    assert res_student.status_code == 403
    assert res_student.json()["code"] == "onboarding_verification_required"

    res_rev = client.post(
        "/api/v1/reviewer/cases/00000000-0000-0000-0000-000000000001/decision/",
        data=json.dumps({"status": "COMMITTEE_REVIEW", "remarks": "Test"}),
        content_type="application/json",
        **_bearer(reviewer),
    )
    assert res_rev.status_code == 403
    assert res_rev.json()["code"] == "onboarding_verification_required"

    res_com = client.post(
        "/api/v1/committee/cases/00000000-0000-0000-0000-000000000001/vote/",
        data=json.dumps({"decision": "APPROVE", "remarks": "Test"}),
        content_type="application/json",
        **_bearer(committee),
    )
    assert res_com.status_code == 403
    assert res_com.json()["code"] == "onboarding_verification_required"

    png_header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    res_banner = client.post(
        "/api/v1/schemes/media/",
        data={"file": SimpleUploadedFile("banner.png", png_header, content_type="image/png")},
        **_bearer(agency),
    )
    assert res_banner.status_code == 403
    assert res_banner.json()["code"] == "onboarding_verification_required"
