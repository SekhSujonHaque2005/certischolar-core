import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection, connections
from django.test import Client, override_settings
from django.utils import timezone

from apps.committees.models import CommitteeVote, ScholarPassport
from apps.documents.models import Application, ApplicationStatus, DocumentType, DocumentVerificationReview, ExtractedField
from apps.documents.workflow import capture_policy
from apps.evaluations.models import EvaluationRecord
from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import Role, User
from apps.notifications.models import EmailOutbox, InboxNotification
from apps.schemes.models import ScholarshipScheme


def _bearer(user: User, secret: str = "jwt-test-secret") -> dict:
    return {"HTTP_AUTHORIZATION": f"Bearer {encode_hs256_jwt(user, secret, acr=user.last_oidc_acr)}"}


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET="jwt-test-secret", OIDC_REQUIRED_ACR="cs-loa2")
def test_end_to_end_application_review_and_committee_quorum(client):
    call_command("seed_schemes")
    ScholarshipScheme.objects.filter(code="lpu-ews-2026").update(deadline=timezone.localdate() + timedelta(days=3))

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
    admin = User.objects.create_user(email="staff-admin@example.test", full_name="Test administrator",
                                     role=Role.ADMIN, last_oidc_acr="cs-loa2")
    outsider = User.objects.create_user(email="foreign-reviewer@example.test", full_name="Other tenant reviewer",
                                        role=Role.REVIEWER, tenant_id="other-tenant", last_oidc_acr="cs-loa2")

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
    assert client.get(f"/api/v1/reviewer/cases/{app_id}/", **_bearer(reviewer)).status_code == 404
    assignment = client.put(
        f"/api/v1/applications/{app_id}/assignment/",
        data=json.dumps({"reviewer_id": str(reviewer.id), "committee_member_ids": [str(dean1.id), str(dean2.id)]}),
        content_type="application/json", HTTP_IF_MATCH=create_res.headers["ETag"], **_bearer(admin),
    )
    assert assignment.status_code == 200

    # Student cannot access reviewer queue.
    assert client.get("/api/v1/reviewer/cases/", **_bearer(student)).status_code == 403

    # 2. Student uploads income certificate PDF.
    pdf = SimpleUploadedFile("income-cert.pdf", b"%PDF-1.4 fixture bytes", content_type="application/pdf")
    upload_res = client.post(
        "/api/v1/documents/upload/",
        {"application_id": app_id, "doc_type": DocumentType.INCOME_CERTIFICATE, "file": pdf},
        **_bearer(student),
    )
    assert upload_res.status_code == 202
    assert upload_res.json()["applicationStatus"] == ApplicationStatus.UNDER_REVIEW
    document = upload_res.json()["document"]
    assert document["status"] == "UPLOADED" and document["extractedFields"] == []
    assert client.get(f"/api/v1/documents/{document['id']}/content/", **_bearer(outsider)).status_code == 404
    download = client.get(f"/api/v1/documents/{document['id']}/content/", **_bearer(reviewer))
    assert download.status_code == 200 and download.content == b"%PDF-1.4 fixture bytes"
    assert download.headers["Content-Disposition"].startswith("attachment;")
    recorded = client.post(
        f"/api/v1/reviewer/documents/{document['id']}/fields/",
        data=json.dumps({"field_name": "annual_income", "value": "180000", "rationale": "Reviewed the supplied certificate."}),
        content_type="application/json", **_bearer(reviewer),
    )
    assert recorded.status_code == 201
    assert recorded.json()["ruleEngineResult"] == "REVIEW_REQUIRED"

    marksheet = client.post(
        "/api/v1/documents/upload/",
        {"application_id": app_id, "doc_type": DocumentType.MARKSHEET_12TH,
         "file": SimpleUploadedFile("marks.pdf", b"%PDF-1.4 marksheet bytes", content_type="application/pdf")},
        **_bearer(student),
    )
    marks_id = marksheet.json()["document"]["id"]
    percentage = client.post(
        f"/api/v1/reviewer/documents/{marks_id}/fields/",
        data=json.dumps({"field_name": "percentage", "value": "78.5", "rationale": "Read the percentage from the supplied marksheet."}),
        content_type="application/json", **_bearer(reviewer),
    )
    assert percentage.status_code == 201
    ScholarshipScheme.objects.filter(code="lpu-ews-2026").update(min_percentage=95)

    # 3. Reviewer corrects annual_income field -> rule engine upgrades to ELIGIBLE.
    income_field = ExtractedField.objects.get(
        document__application_id=app_id, field_name="annual_income"
    )
    correct_res = client.post(
        f"/api/v1/reviewer/fields/{income_field.id}/correct/",
        data=json.dumps(
            {"corrected_value": "181000", "rationale": "Transcribed the corrected amount from page 1."}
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
    student_case = client.get(f"/api/v1/applications/{app_id}/", **_bearer(student)).json()
    assert "reviewerRemarks" not in student_case
    assert "correctionRationale" not in student_case["documents"][0]["extractedFields"][0]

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
        HTTP_IDEMPOTENCY_KEY="record-dean-two-vote", **_bearer(dean2),
    )
    assert v2.status_code == 200
    assert v2.json()["status"] == ApplicationStatus.FINAL_AWARDED
    assert v2.json()["scholarPassport"]["passportCode"].startswith("CS-PASS-")
    repeat = client.post(
        f"/api/v1/committee/cases/{app_id}/vote/",
        data=json.dumps({"decision": "APPROVE", "remarks": "Concurred."}),
        content_type="application/json", HTTP_IDEMPOTENCY_KEY="record-dean-two-vote", **_bearer(dean2),
    )
    assert repeat.headers["Idempotency-Replayed"] == "true"
    assert repeat.json()["scholarPassport"] == v2.json()["scholarPassport"]
    assert client.get(f"/api/v1/applications/{app_id}/audit/", **_bearer(admin)).json()["count"] >= 8
    inbox = client.get("/api/v1/notifications/inbox/?unread=true", **_bearer(student)).json()
    assert {item["kind"] for item in inbox["results"]} == {"application_submitted", "scholar_passport_issued"}
    notification = inbox["results"][0]
    mark_url = f"/api/v1/notifications/inbox/{notification['id']}/read/"
    assert client.post(mark_url, {}, content_type="application/json", **_bearer(reviewer)).status_code == 403
    marked = client.post(mark_url, {}, content_type="application/json", **_bearer(student))
    assert marked.status_code == 200 and marked.json()["readAt"]
    assert client.get("/api/v1/notifications/inbox/?unread=true", **_bearer(student)).json()["count"] == 1

    # 5. Student retrieves issued ScholarPassport.
    passports = client.get("/api/v1/committee/passports/", **_bearer(student))
    assert passports.status_code == 200
    assert passports.json()["count"] == 1
    assert EvaluationRecord.objects.filter(application_id=app_id).count() == 6
    assert CommitteeVote.objects.filter(application_id=app_id).count() == 2
    assert ScholarPassport.objects.filter(application_id=app_id).count() == 1

    # 6. Analytics overview reports live aggregates for committee/admin.
    analytics = client.get("/api/v1/analytics/overview/", **_bearer(dean1))
    assert analytics.status_code == 200
    assert analytics.json()["passportsIssuedCount"] == 1
    assert analytics.json()["activeSchemesCount"] == 6


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET="jwt-test-secret")
def test_draft_lifecycle_and_idempotent_submission(client):
    call_command("seed_schemes")
    ScholarshipScheme.objects.filter(code="lpu-ews-2026").update(deadline=timezone.localdate() + timedelta(days=3))
    student = User.objects.create_user(email="draft@example.test", full_name="Test student")
    other = User.objects.create_user(email="other@example.test", full_name="Other student")
    headers = _bearer(student)
    payload = {"scheme_code": "lpu-ews-2026", "declared_percentage": "75.5"}
    made = client.post("/api/v1/applications/", payload, content_type="application/json",
                       HTTP_IDEMPOTENCY_KEY="create-one", **headers)
    assert made.status_code == 201
    repeated = client.post("/api/v1/applications/", payload, content_type="application/json",
                           HTTP_IDEMPOTENCY_KEY="create-one", **headers)
    assert repeated.status_code == 201 and repeated.headers["Idempotency-Replayed"] == "true"
    conflict = client.post("/api/v1/applications/", {**payload, "submit": True}, content_type="application/json",
                           HTTP_IDEMPOTENCY_KEY="create-one", **headers)
    assert conflict.status_code == 409

    resource = f"/api/v1/applications/{made.json()['id']}/"
    hidden = client.get(resource, **_bearer(other))
    assert hidden.status_code == 404 and hidden.json()["requestId"] == hidden.headers["X-Request-ID"]
    with override_settings(CORS_ALLOWED_ORIGINS=["https://student.example.test"]):
        bad_page = client.get("/api/v1/applications/?limit=0", HTTP_ORIGIN="https://student.example.test", **headers)
        assert int(bad_page.headers["Content-Length"]) == len(bad_page.content)
        assert bad_page.headers["Access-Control-Allow-Origin"] == "https://student.example.test"
        assert "ETag" in bad_page.headers["Access-Control-Expose-Headers"]
    update = {"declared_annual_income": "100000"}
    assert client.patch(resource, update, content_type="application/json", **headers).status_code == 428
    changed = client.patch(resource, update, content_type="application/json", HTTP_IF_MATCH=made.headers["ETag"], **headers)
    assert changed.status_code == 200 and changed.headers["ETag"] != made.headers["ETag"]
    assert client.patch(resource, update, content_type="application/json", HTTP_IF_MATCH=made.headers["ETag"], **headers).status_code == 412

    submitted = client.post(resource + "submit/", {}, content_type="application/json", HTTP_IF_MATCH=changed.headers["ETag"],
                            HTTP_IDEMPOTENCY_KEY="submit-one", **headers)
    assert submitted.status_code == 200 and submitted.json()["status"] == "SUBMITTED"
    replay = client.post(resource + "submit/", {}, content_type="application/json", HTTP_IF_MATCH=changed.headers["ETag"],
                         HTTP_IDEMPOTENCY_KEY="submit-one", **headers)
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert EvaluationRecord.objects.count() == 1
    withdrawn = client.post(resource + "withdraw/", {}, content_type="application/json",
                            HTTP_IF_MATCH=submitted.headers["ETag"], **headers)
    assert withdrawn.status_code == 200 and withdrawn.json()["status"] == "WITHDRAWN"
    assert client.get("/api/v1/applications/?limit=101", **headers).status_code == 400


@pytest.mark.django_db
@override_settings(AUTH_JWT_SECRET="jwt-test-secret", OIDC_REQUIRED_ACR="cs-loa2")
def test_manual_document_review_is_private_versioned_and_idempotent(client):
    call_command("seed_schemes")
    scheme = ScholarshipScheme.objects.get(code="lpu-ews-2026")
    student = User.objects.create_user(email="document-owner@example.test", role=Role.STUDENT)
    reviewer = User.objects.create_user(email="inspector@example.test", role=Role.REVIEWER, last_oidc_acr="cs-loa2")
    other = User.objects.create_user(email="other-reviewer@example.test", role=Role.REVIEWER, last_oidc_acr="cs-loa2")
    app = Application.objects.create(applicant=student, scheme=scheme, assigned_reviewer=reviewer,
                                     status=ApplicationStatus.SUBMITTED, policy_snapshot=capture_policy(scheme))

    def upload(content):
        return client.post("/api/v1/documents/upload/", {
            "application_id": str(app.id), "doc_type": DocumentType.INCOME_CERTIFICATE,
            "file": SimpleUploadedFile("income.pdf", content, content_type="application/pdf"),
        }, **_bearer(student))

    original = upload(b"%PDF-1.4 manual-review original").json()["document"]
    url = f"/api/v1/documents/{original['id']}/verification/"
    initial = client.get(url, **_bearer(reviewer))
    assert initial.json() == {"documentId": original["id"], "isCurrentVersion": True, "manualReview": None}
    assert client.get(url, **_bearer(other)).status_code == 404

    payload = {"result": "INCONCLUSIVE", "rationale": "The issuer stamp is unreadable."}
    assert client.post(url, payload, content_type="application/json", **_bearer(student)).status_code == 403
    assert client.post(url, payload, content_type="application/json", **_bearer(other)).status_code == 404
    assert client.post(url, payload, content_type="application/json", **_bearer(reviewer)).status_code == 428
    headers = {**_bearer(reviewer), "HTTP_IF_MATCH": initial.headers["ETag"]}
    assert client.post(url, {**payload, "result": "VERIFIED"}, content_type="application/json", **headers).status_code == 400

    first = client.post(url, payload, content_type="application/json", HTTP_IDEMPOTENCY_KEY="inspection-first", **headers)
    assert first.status_code == 201
    review = first.json()["manualReview"]
    assert review["result"] == "INCONCLUSIVE"
    assert review["documentSha256"] == original["sha256"]
    assert review["reviewerId"] == str(reviewer.id)
    assert review["rationale"] == payload["rationale"]
    assert client.get(url, **_bearer(student)).json()["manualReview"] == {
        key: review[key] for key in ("id", "result", "recordedAt")
    }

    retry = client.post(url, payload, content_type="application/json", HTTP_IDEMPOTENCY_KEY="inspection-first", **headers)
    assert retry.status_code == 201
    assert retry.headers["Idempotency-Replayed"] == "true"
    assert retry.json() == first.json()
    corrected = {"result": "DISCREPANCY", "rationale": "Issue date differs from the application details."}
    assert client.post(url, corrected, content_type="application/json", HTTP_IDEMPOTENCY_KEY="inspection-first", **headers).status_code == 409
    assert client.post(url, corrected, content_type="application/json", **headers).status_code == 412
    headers["HTTP_IF_MATCH"] = first.headers["ETag"]
    assert client.post(url, corrected, content_type="application/json", **headers).status_code == 201
    assert DocumentVerificationReview.objects.filter(document_id=original["id"]).count() == 2
    assert app.workflow_events.filter(event="document.manual_review_recorded").count() == 2

    replacement = upload(b"%PDF-1.4 manual-review replacement")
    assert replacement.status_code == 202
    replacement_id = replacement.json()["document"]["id"]
    assert client.get(f"/api/v1/documents/{replacement_id}/verification/", **_bearer(reviewer)).json()["manualReview"] is None
    historical = client.get(url, **_bearer(reviewer)).json()
    assert historical["isCurrentVersion"] is False
    assert historical["manualReview"]["result"] == "DISCREPANCY"
    headers["HTTP_IF_MATCH"] = replacement.headers["ETag"]
    assert client.post(url, payload, content_type="application/json", **headers).status_code == 409
    app.refresh_from_db()
    assert app.rule_engine_result == "REVIEW_REQUIRED"
    assert app.documents.get(pk=original["id"]).status == "UPLOADED"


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


@pytest.mark.django_db(transaction=True)
@override_settings(AUTH_JWT_SECRET="jwt-test-secret", OIDC_REQUIRED_ACR="cs-loa2")
def test_concurrent_quorum_creates_exactly_one_award():
    if connection.vendor != "postgresql":
        pytest.skip("Concurrency assertion requires PostgreSQL row locking")
    call_command("seed_schemes")
    scheme = ScholarshipScheme.objects.get(code="lpu-ews-2026")
    student = User.objects.create_user(email="quorum-student@example.test", full_name="Fixture student")
    members = [
        User.objects.create_user(email=f"panel-{i}@example.test", full_name=f"Fixture member {i}",
                                 role=Role.COMMITTEE, last_oidc_acr="cs-loa2")
        for i in range(2)
    ]
    app = Application.objects.create(
        applicant=student, scheme=scheme, status=ApplicationStatus.COMMITTEE_REVIEW,
        policy_snapshot=capture_policy(scheme), rule_engine_result="ELIGIBLE",
    )
    app.committee_members.set(members)

    def vote(member):
        try:
            return Client().post(
                f"/api/v1/committee/cases/{app.id}/vote/",
                {"decision": "APPROVE", "remarks": "Reviewed by the assigned panel."},
                content_type="application/json", **_bearer(member),
            ).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(vote, members)) == [200, 200]
    app.refresh_from_db()
    assert app.status == ApplicationStatus.FINAL_AWARDED
    assert ScholarPassport.objects.filter(application=app).count() == 1
    assert InboxNotification.objects.filter(application=app, kind="scholar_passport_issued").count() == 1
    assert EmailOutbox.objects.filter(template_name="scholar_passport_issued").count() == 1
