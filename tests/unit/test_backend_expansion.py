"""Run representative institutional, document, agency and exchange API workflows."""

import hashlib
import hmac
from datetime import timedelta

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.committees.models import ScholarPassport
from apps.documents.models import Application, ApplicationStatus, DocumentOCR, DocumentUploadChunk, DocumentUploadSession
from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import Role, User
from apps.institutions.models import Institution, InstitutionEvent
from apps.notifications.models import EmailOutbox, OutboxReplayRequest
from apps.notifications.publisher import queue_email_notification
from apps.schemes.models import ScholarshipScheme

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def api_settings(settings):
    settings.DEBUG = True
    settings.AUTH_JWT_SECRET = "workspace-fixture"
    settings.CORE_INTERNAL_SECRET = "fixture-gateway-secret"
    settings.OIDC_REQUIRED_ACR = "test-level"
    settings.DOCUMENT_VERIFICATION_SANDBOX = True
    settings.PARTNER_EXCHANGE_SANDBOX = True
    settings.SOURCE_INGESTION_SANDBOX = True
    settings.DOCUMENT_OCR_ENABLED = True


@pytest.fixture
def accounts():
    tenant = Institution.objects.create(id="institution-test", name="Synthetic Test University", sandbox_only=True)

    def member(name, role, *perms, other=False):
        user = User.objects.create_user(
            email=f"{name}@example.test", full_name=name, role=role, tenant_id="lpu-main" if other else tenant.pk,
        )
        user.user_permissions.add(*Permission.objects.filter(codename__in=perms))
        return user

    return tenant, member


def headers(actor, response=None, *, key=None):
    result = {"HTTP_AUTHORIZATION": f"Bearer {encode_hs256_jwt(actor, 'workspace-fixture', acr='test-level')}"}
    if response is not None:
        result["HTTP_IF_MATCH"] = response.headers["ETag"]
    if key is not None:
        result["HTTP_IDEMPOTENCY_KEY"] = key
    return result


def send(client, method, route, actor, data=None, response=None, *, key=None):
    return getattr(client, method)(route, data or {}, content_type="application/json", **headers(actor, response, key=key))


def make_application(tenant, student, status=ApplicationStatus.DRAFT):
    scheme = ScholarshipScheme.objects.create(
        code="expansion-test", title="Synthetic Award", deadline=timezone.localdate() + timedelta(days=30),
        institution=tenant,
    )
    return Application.objects.create(scheme=scheme, applicant=student, status=status)


def test_staff_invite_scheme_release_and_tenant_scope(client, accounts):
    tenant, member = accounts
    author = member("author", Role.ADMIN, "manage_staff", "approve_scheme_changes")
    reviewer = member("reviewer-admin", Role.ADMIN, "approve_scheme_changes", "export_institution_audit")
    outsider = member("outside", Role.ADMIN, "approve_scheme_changes", other=True)
    today = timezone.localdate()
    cycles = "/api/v1/admin/academic-cycles/"
    cycle = send(client, "post", cycles, author, {
        "code": "test-cycle", "starts_on": today.isoformat(), "ends_on": (today + timedelta(days=60)).isoformat(),
    })
    assert cycle.status_code == 201, cycle.json()
    assert client.get(cycle.headers["Location"], **headers(outsider)).status_code == 404
    proposed = send(client, "post", "/api/v1/admin/scheme-changes/", author, {
        "scheme_code": "governed-test", "effective_on": today.isoformat(),
        "definition": {
            "title": "Test allocation", "publisher": tenant.name, "category": "Merit", "education_level": "UG",
            "location": "Punjab", "benefit_summary": "Test tuition support", "description": "A synthetic scheme.",
            "academic_cycle": "test-cycle", "deadline": (today + timedelta(days=30)).isoformat(),
            "is_active": True, "quota_seats": 3,
        },
    })
    assert proposed.status_code == 201, proposed.json()
    route = proposed.headers["Location"] + "transition/"
    decision = {"action": "APPROVE", "reason": "Checked the independent source."}
    assert send(client, "post", route, author, decision, proposed).status_code == 403
    approved = send(client, "post", route, reviewer, decision, proposed)
    assert approved.status_code == 200, approved.json()
    release = send(client, "post", route, reviewer, {"action": "APPLY", "reason": "Release is effective."}, approved)
    assert release.json()["status"] == "APPLIED"
    assert ScholarshipScheme.objects.get(code="governed-test").institution_id == tenant.pk
    assert client.get("/api/v1/schemes/governed-test/").status_code == 200
    assert client.get("/api/v1/admin/audit-events/", **headers(reviewer)).json()["count"] == 4
    cycle_url = cycle.headers["Location"]
    cycle_payload = {"code": "test-cycle", "starts_on": today.isoformat()}
    conflict = send(client, "put", cycle_url, author, {
        **cycle_payload, "ends_on": (today + timedelta(days=29)).isoformat(),
    }, cycle)
    assert conflict.status_code == 409
    assert client.get(cycle_url, **headers(author)).headers["ETag"] == cycle.headers["ETag"]
    valid_update = send(client, "put", cycle_url, author, {
        **cycle_payload, "ends_on": (today + timedelta(days=30)).isoformat(),
    }, cycle)
    assert valid_update.status_code == 200, valid_update.json()
    body = {
        "email": "invited@example.test", "sub": "test-sso-1", "iss": "https://login.example.test",
        "primary_role": "reviewer", "tenant_id": tenant.pk, "acr": "test-level",
    }

    def sync():
        return client.post("/internal/v1/auth/oidc-sync", body, content_type="application/json",
                           HTTP_X_INTERNAL_SECRET="fixture-gateway-secret")

    assert sync().status_code == 403
    invite = send(client, "post", "/api/v1/admin/staff-invitations/", author, {
        "email": body["email"], "role": "reviewer", "reason": "Review assignment.",
    })
    assert invite.status_code == 201, invite.json()
    assert sync().status_code == 200
    invitee = User.objects.get(email=body["email"])
    before = headers(invitee)
    staff_path = f"/api/v1/admin/staff/{invitee.pk}/"
    staff = client.get(staff_path, **headers(author))
    assert send(client, "patch", staff_path, author, {"active": False, "reason": "End of assignment."}, staff).status_code == 200
    assert client.get("/api/v1/auth/session/", **before).status_code == 401
    assert InstitutionEvent.objects.filter(kind="staff.invitation_accepted", institution=tenant).exists()


def test_expired_upload_replay_returns_gone_before_and_after_pruning(client, accounts):
    tenant, member = accounts
    owner = member("expiry-owner", Role.STUDENT)
    app = make_application(tenant, owner)
    route = f"/api/v1/applications/{app.pk}/uploads/"
    data = {
        "file_name": "synthetic.pdf", "mime_type": "application/pdf", "size": 16,
        "sha256": hashlib.sha256(b"synthetic").hexdigest(), "doc_type": "MARKSHEET_12TH",
    }
    invalid = send(client, "post", route, owner, {**data, "file_name": "invalid\ud800.pdf"})
    assert invalid.status_code == 400
    begun = send(client, "post", route, owner, data, key="expired-upload")
    assert begun.status_code == 201
    staged = DocumentUploadSession.objects.filter(pk=begun.json()["id"])
    staged.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert send(client, "post", route, owner, data, key="expired-upload").status_code == 410
    call_command("prune_upload_staging")
    assert not staged.exists()
    assert send(client, "post", route, owner, data, key="expired-upload").status_code == 410
    assert send(client, "post", route, owner, data, key="replacement-upload").status_code == 201


def test_resumable_upload_retries_scoping_and_ocr_history(client, accounts, monkeypatch):
    tenant, member = accounts
    owner, other = member("owner", Role.STUDENT), member("other", Role.STUDENT)
    app = make_application(tenant, owner)
    reviewer = member("operator", Role.ADMIN)
    route = f"/api/v1/applications/{app.pk}/uploads/"
    data = b"%PDF-1.4 " + b"a" * (256 * 1024) + b"ends here"
    digest = hashlib.sha256(data).hexdigest()
    args = {"file_name": "synthetic.pdf", "mime_type": "application/pdf", "size": len(data), "sha256": digest,
            "doc_type": "MARKSHEET_12TH"}
    begun = send(client, "post", route, owner, args, key="upload-sequence")
    assert begun.status_code == 201, begun.json()
    session = begun.headers["Location"]
    assert send(client, "post", route, owner, args, key="upload-sequence").headers["Location"] == session
    assert client.get(session, **headers(other)).status_code == 404
    assert send(client, "post", session + "complete/", owner).status_code == 409
    cutoff = begun.json()["chunkSize"]

    def put(offset, chunk):
        return client.put(f"{session}chunks/{offset}/", chunk, content_type="application/octet-stream", **headers(owner))

    assert put(cutoff, data[cutoff:]).status_code == 409
    assert put(0, data[:cutoff]).json()["nextOffset"] == cutoff
    assert put(0, data[:cutoff]).status_code == 200
    assert put(0, b"changed").status_code == 409
    assert put(cutoff, data[cutoff:]).json()["nextOffset"] == len(data)
    scans = []
    monkeypatch.setattr("apps.documents.views.scan_upload", scans.append)
    ready = send(client, "post", session + "complete/", owner)
    assert ready.status_code == 202, ready.json()
    assert send(client, "post", session + "complete/", owner).headers["Idempotency-Replayed"] == "true"
    assert len(scans) == 1 and scans[0] == data
    assert not DocumentUploadChunk.objects.exists()
    history = client.get(f"/api/v1/applications/{app.pk}/documents/", **headers(owner))
    assert history.json()["results"][0]["isCurrent"] is True
    document = ready.json()["document"]["id"]
    DocumentOCR.objects.filter(pk=document).update(state=DocumentOCR.State.FAILED, reason="OCR_TIMEOUT", attempts=3)
    ocr_path = f"/api/v1/documents/{document}/ocr-runs/"
    accepted = send(client, "post", ocr_path, reviewer, {"reason": "Retry on a healthy worker."}, ready, key="ocr-retry")
    assert accepted.status_code == 202, accepted.json()
    assert DocumentOCR.objects.get(pk=document).state == DocumentOCR.State.QUEUED
    assert client.get(ocr_path, **headers(reviewer)).json()["results"][0]["reason"] == "OCR_TIMEOUT"


def test_sandbox_oauth_is_single_use_and_consent_scoped(client, accounts, settings):
    tenant, member = accounts
    student = member("student", Role.STUDENT)
    app = make_application(tenant, student)
    upload = client.post("/api/v1/documents/upload/", {
        "application_id": str(app.pk), "doc_type": "MARKSHEET_12TH",
        "file": SimpleUploadedFile("synthetic.pdf", b"%PDF-1.4 fixture", content_type="application/pdf"),
    }, **headers(student))
    base = f"/api/v1/documents/{upload.json()['document']['id']}/"
    consent = send(client, "post", base + "source-checks/", student, {"source": "DIGILOCKER_NAD", "consent": True})
    body = {"consent_id": consent.json()["id"], "fixture": "MATCH"}
    start = send(client, "post", base + "provider-checks/", student, body).json()
    challenge = {"authorize": True, "code_challenge": start["codeChallenge"], "state": start["state"]}
    code = send(client, "post", start["authorizationPath"], student, challenge).json()
    assert send(client, "post", start["completionPath"], student, {"state": "tampered", "code": code["code"]}).status_code == 400
    result = send(client, "post", start["completionPath"], student, {"state": start["state"], "code": code["code"]})
    assert result.json()["outcome"] == "SIMULATED_MATCH" and result.json()["authoritative"] is False
    assert send(client, "post", start["completionPath"], student, code | {"mode": "SIMULATED"}).status_code == 400
    assert send(client, "post", start["completionPath"], student, {"state": start["state"], "code": code["code"]}).status_code == 409
    assert client.get(base + "source-checks/", **headers(student)).json()["checks"][0]["outcome"] == "PENDING"
    settings.DEBUG = False
    assert client.get(base + "provider-checks/", **headers(student)).status_code == 404


def test_agency_moderation_requires_authority_and_dual_control(client, accounts):
    tenant, member = accounts
    tenant.sandbox_only = False
    tenant.save(update_fields=["sandbox_only"])
    publisher = member("publisher", Role.AGENCY)
    admin = member("moderator", Role.ADMIN, "verify_agency", "moderate_opportunity")
    independent = member("independent", Role.ADMIN, "moderate_opportunity")
    student = member("student", Role.STUDENT)
    agency_details = {
        "name": "Synthetic Trust", "registration_id": "SYN-001", "website": "https://synthetic.example.test/",
        "contact_email": "office@synthetic.example.test", "office_address": "Synthetic office",
        "organisation_evidence": "QA file 1", "representative_evidence": "QA file 2",
    }
    agency = send(client, "post", "/api/v1/agencies/", publisher, agency_details)
    assert agency.status_code == 201, agency.json()
    home = agency.headers["Location"]
    today = timezone.localdate()
    listing = {
        "title": "Synthetic scholarship", "category": "Merit", "education_level": "UG", "location": "Punjab",
        "description": "Testing publication", "benefit": "Synthetic support", "authority_reference": "QA circular",
        "application_url": "https://synthetic.example.test/apply", "deadline": (today + timedelta(days=5)).isoformat(),
        "minimum_percentage": "75",
    }
    assert send(client, "post", home + "listings/", publisher, listing).status_code == 409
    def attach(kind):
        body = b"%PDF-1.4 " + kind.encode()
        attached = client.post(home + "evidence/", {
            "kind": kind, "file": SimpleUploadedFile("authority.pdf", body, content_type="application/pdf"),
        }, **headers(publisher))
        assert attached.status_code == 201, attached.json()
        original = client.get(home + f"evidence/{attached.json()['id']}/content/", **headers(admin))
        assert original.content == body
        return attached.json()["id"]

    agency = send(client, "put", home, publisher, {
        **agency_details, "organisation_evidence": attach("ORGANISATION"),
        "representative_evidence": attach("REPRESENTATIVE"),
    }, agency)
    assert agency.status_code == 200, agency.json()
    submitted = send(client, "post", home + "transition/", publisher, {"action": "SUBMIT", "reason": "Submitted."}, agency)
    verified = send(client, "post", home + "transition/", admin, {
        "action": "VERIFY", "reason": "Synthetic independent evidence review.", "organisation_verified": True,
        "representative_verified": True, "expires_on": (today + timedelta(days=10)).isoformat(),
    }, submitted)
    assert verified.json()["authorityCurrent"] is True
    listing["authority_reference"] = attach("LISTING")
    created = send(client, "post", home + "listings/", publisher, listing)
    assert created.status_code == 201, created.json()
    transition = created.headers["Location"] + "transition/"
    public = f"/api/v1/marketplace/opportunities/{created.json()['id']}/"
    assert client.get(public).status_code == 404
    submitted = send(client, "post", transition, publisher, {"action": "SUBMIT", "reason": "Submitted."}, created)
    approved = send(client, "post", transition, admin, {"action": "APPROVE", "reason": "Reviewed.", "high_risk": True}, submitted)
    assert client.get(public).status_code == 404
    publish = {"action": "PUBLISH", "reason": "Second review."}
    assert send(client, "post", transition, admin, publish, approved).status_code == 403
    published = send(client, "post", transition, independent, publish, approved)
    assert published.status_code == 200, published.json()
    assert "authorityReference" not in client.get(public).json()
    assert client.get(home + "listings/", **headers(publisher)).json()["count"] == 1
    assert send(client, "post", public + "match/", student, {"declared_percentage": "76"}).json()["checks"][0]["passed"]
    complaint = send(client, "post", public + "complaints/", student, {"category": "FRAUD", "description": "Synthetic report."})
    assert complaint.status_code == 201
    assert client.get("/api/v1/marketplace/complaints/", **headers(publisher)).status_code == 403
    assert send(client, "post", transition, admin, {"action": "SUSPEND", "reason": "Investigating."}, published).status_code == 200
    assert client.get(public).status_code == 404


def test_source_snapshots_deduplicate_and_guidance_only_uses_current_policy(client, accounts):
    tenant, member = accounts
    author = member("source-author", Role.ADMIN)
    approver = member("source-reviewer", Role.ADMIN, "approve_source", "approve_policy_content")
    student = member("learner", Role.STUDENT)
    app = make_application(tenant, student)
    created = send(client, "post", "/api/v1/sources/", author, {
        "name": "Synthetic feed", "source_url": "https://feed.example.test/catalogue",
        "kind": "API", "terms_reference": "Test use terms",
    })
    assert created.status_code == 201, created.json()
    path = created.headers["Location"]
    expiry = (timezone.localdate() + timedelta(days=30)).isoformat()
    source = send(client, "post", path + "transition/", approver, {
        "action": "APPROVE", "reason": "Test source terms reviewed.", "expires_on": expiry,
    }, created)
    assert source.status_code == 200, source.json()
    items = [{
        "external_id": "fixture1", "title": "Synthetic opportunity", "category": "Merit", "location": "Punjab",
        "benefit": "Test award", "deadline": expiry, "URL": "https://feed.example.test/fixture1",
    }]
    first = send(client, "post", path + "snapshots/", approver, {"schema_version": 1, "items": items})
    assert first.status_code == 201 and first.json()["changes"]["added"] == ["fixture1"]
    assert send(client, "post", path + "snapshots/", approver, {"schema_version": 1, "items": items}).status_code == 200
    items[0]["title"] = "Updated synthetic award"
    changed = send(client, "post", path + "snapshots/", approver, {"schema_version": 1, "items": items})
    assert changed.json()["changes"]["updated"] == ["fixture1"]
    assert client.get(first.headers["Location"], **headers(author)).json()["items"][0]["title"] == "Synthetic opportunity"
    catalogue = client.get("/api/v1/marketplace/catalogue/").json()["results"]
    assert catalogue[0]["kind"] == "INSTITUTION"
    assert all(item["kind"] != "SOURCE" for item in catalogue)

    circular_data = {
        "scheme_code": app.scheme.code, "title": "Synthetic admissions circular", "reference": "SYN-CIRC-1",
        "source_locale": "en", "clauses": [{"page": 2, "paragraph": "2.1", "text": "Applicants must achieve at least 75%."}],
    }
    circular = send(client, "post", "/api/v1/policy/circulars/", author, circular_data)
    assert circular.status_code == 201
    policy = circular.headers["Location"]
    guidance_path = "/api/v1/support/guidance/"
    question = {"query": "Applicants 75%", "scheme_code": app.scheme.code, "locale": "hi"}
    assert send(client, "post", guidance_path, student, question).json()["status"] == "INSUFFICIENT_EVIDENCE"
    published = send(client, "post", policy + "transition/", approver, {"action": "PUBLISH", "reason": "Reviewed."}, circular)
    assert published.status_code == 200
    translation = send(client, "post", policy + "translations/", author, {
        "locale": "hi", "paragraphs": ["अनुमोदित परीक्षण अनुच्छेद 75%।"],
    })
    translated = send(client, "post", translation.headers["Location"], approver, {"reason": "Checked against source."}, translation)
    assert translated.status_code == 200
    result = send(client, "post", guidance_path, student, question).json()["citations"][0]
    assert result["sourceText"] == circular_data["clauses"][0]["text"] and result["textLocale"] == "hi"
    assert result["page"] == 2 and result["paragraph"] == "2.1"
    suggestions = client.get(policy + "draft-suggestions/", **headers(author)).json()
    assert suggestions["requiresReview"] and suggestions["candidates"][0]["value"] == "75"
    assert send(client, "post", policy + "transition/", approver, {"action": "WITHDRAW", "reason": "Replaced."}, published).status_code == 200
    assert send(client, "post", guidance_path, student, question).json()["status"] == "INSUFFICIENT_EVIDENCE"


def test_passport_grant_is_scope_limited_and_revocation_blocks_retry(client, accounts):
    tenant, member = accounts
    proposer = member("proposer", Role.ADMIN)
    approver = member("approver", Role.ADMIN, "approve_partner")
    student = member("student", Role.STUDENT)
    app = make_application(tenant, student, ApplicationStatus.FINAL_AWARDED)
    passport = ScholarPassport.objects.create(application=app, academic_cycle="test-cycle", awarded_benefit="Synthetic fee grant")
    root = f"/api/v1/passports/{passport.pk}/"
    partner = send(client, "post", "/api/v1/partners/clients/", proposer, {
        "name": "Synthetic Partner", "contract_reference": "QA scope fixture", "fields": ["academicCycle", "schemeCode"],
    })
    assert partner.status_code == 201, partner.json()
    path = partner.headers["Location"]
    approved = send(client, "post", path + "transition/", approver, {"action": "APPROVE", "reason": "Test scope."}, partner)
    assert approved.status_code == 200
    key = send(client, "post", path + "keys/", approver, {"label": "test integration"})
    assert key.status_code == 201
    subscription = send(client, "post", path + "webhook-subscriptions/", approver, {
        "event_types": ["referral.delivered", "consent.revoked"],
    })
    assert subscription.status_code == 201
    auth = {"HTTP_AUTHORIZATION": "Bearer " + key.json()["token"]}
    data = {"partner_id": partner.json()["id"], "fields": ["schemeCode"], "purpose": "SCHOLARSHIP_REFERRAL"}
    preview = send(client, "post", root + "disclosure-preview/", student, data)
    assert preview.status_code == 200
    consent = send(client, "post", root + "consents/", student, {
        **data, "preview_digest": preview.json()["previewDigest"], "confirmed": True,
    })
    assert consent.status_code == 201, consent.json()
    referral = send(client, "post", root + "referrals/", student, {"consent_id": consent.json()["id"]})
    assert referral.status_code == 201, referral.json()
    transfer = f"/api/v1/partners/sandbox/referrals/{referral.json()['id']}/disclosure/"
    response = client.post(transfer, {}, content_type="application/json", **auth)
    assert response.status_code == 200, response.json()
    assert response.json()["disclosure"]["claims"] == {"schemeCode": app.scheme.code}
    assert client.post(transfer, {}, content_type="application/json", **auth).json()["receipt"] == response.json()["receipt"]
    event_root = "/api/v1/partners/sandbox/events/"
    events = client.get(event_root, **auth).json()["results"]
    delivery_path = event_root + f"{events[0]['id']}/deliver/"
    envelope = client.post(delivery_path, {}, content_type="application/json", **auth)
    data_to_sign = envelope.headers["X-CertiScholar-Timestamp"].encode() + b"." + envelope.content
    signature = hmac.new(subscription.json()["signingSecret"].encode(), data_to_sign, hashlib.sha256).hexdigest()
    assert envelope.headers["X-CertiScholar-Signature"] == "v1=" + signature
    assert envelope.json()["eventType"] == "referral.delivered"
    assert client.post(delivery_path.replace("/deliver/", "/ack/"), {}, content_type="application/json", **auth).json()["acknowledged"]
    assert send(client, "delete", root + f"consents/{consent.json()['id']}/", student).json()["status"] == "REVOKED"
    assert client.post(transfer, {}, content_type="application/json", **auth).status_code == 409
    assert client.get(root + "receipts/", **headers(student)).json()["count"] == 1
    assert client.get(event_root, **auth).json()["results"][0]["eventType"] == "consent.revoked"


def test_outbox_admin_is_read_only_and_only_audits_safe_recovery(client, django_capture_on_commit_callbacks, monkeypatch):
    admin = User.objects.create_superuser(email="operator@example.test", password=None)
    client.force_login(admin)
    pending = EmailOutbox.objects.create(to_email="student@example.test", template_name="fixture")
    delivered = EmailOutbox.objects.create(to_email="student@example.test", template_name="fixture", status=EmailOutbox.STATUS_DELIVERED)
    assert client.get(reverse("admin:notifications_emailoutbox_add")).status_code == 403
    calls = []
    monkeypatch.setattr("apps.notifications.admin.publish_outbox_to_stream", lambda job_id: calls.append(job_id))
    with django_capture_on_commit_callbacks(execute=True):
        result = client.post(reverse("admin:notifications_emailoutbox_changelist"), {
            "action": "republish_to_stream", "_selected_action": [str(pending.pk), str(delivered.pk)],
        })
    assert result.status_code == 302
    assert calls == [pending.pk]
    assert list(OutboxReplayRequest.objects.values_list("job_id", flat=True)) == [pending.pk]


def test_document_profile_fixtures_pin_real_intake_and_approved_templates_render_safely(client, accounts):
    tenant, member = accounts
    author = member("author", Role.ADMIN, "publish_document_profile")
    verifier = member("verifier", Role.ADMIN, "publish_document_profile", "approve_notification_template")
    student = member("student", Role.STUDENT)
    app = make_application(tenant, student)
    profile = send(client, "post", "/api/v1/admin/document-profiles/", author, {
        "document_type": "MARKSHEET_12TH", "kind": "EXTRACTION", "source_reference": "Synthetic profile fixture",
        "definition": {"percentage": ["Final Percent"]},
    })
    assert profile.status_code == 201
    path = profile.headers["Location"]
    tested = send(client, "post", path + "test/", author, {"fixtures": [
        {"input": "Final Percent: 85", "expected": {"percentage": "85"}},
        {"input": "Unrecognized field : 90", "expected": {}},
    ]}, profile)
    assert tested.json()["status"] == "TESTED", tested.json()
    assert send(client, "post", path + "publish/", author, {"reason": "My own profile."}, tested).status_code == 403
    assert send(client, "post", path + "publish/", verifier, {"reason": "Reviewed fixtures."}, tested).status_code == 200
    uploaded = client.post("/api/v1/documents/upload/", {
        "application_id": str(app.pk), "doc_type": "MARKSHEET_12TH",
        "file": SimpleUploadedFile("test.pdf", b"%PDF-1.4 test", content_type="application/pdf"),
    }, **headers(student))
    job = DocumentOCR.objects.get(pk=uploaded.json()["document"]["id"])
    assert job.profile_snapshot["id"] == profile.json()["id"]
    from apps.documents.ocr_jobs import claim, finish
    finish(claim(), result={
        "pages": [{"page": 1, "text": "Class XII; Final Percent: 89", "lines": [], "confidence": .9}],
        "reason": "",
    })
    assert job.document.extracted_fields.get(field_name="percentage").extracted_value == "89"
    job.refresh_from_db()
    assert job.classification["status"] == "COMPATIBLE"

    template = send(client, "post", "/api/v1/admin/notification-templates/", author, {
        "name": "application_submitted", "subject": "Application {{application_number}}",
        "text": "Thank you, {{recipient_name}}.",
    })
    assert template.status_code == 201
    active = send(client, "post", template.headers["Location"] + "transition/", verifier, {
        "action": "PUBLISH", "reason": "Approved standard copy.",
    }, template)
    assert active.status_code == 200
    row = queue_email_notification(
        tenant_id=tenant.pk, template_name="application_submitted", app_number="QA-1",
        recipient_name="<sample>", to_email=student.email,
    )
    assert str(row.template_revision_id) == template.json()["id"]
    assert row.context_json["subject"] == "Application QA-1"
    assert "&lt;sample&gt;" in row.context_json["html_body"]


def test_award_milestones_require_recipient_acceptance_and_order(client, accounts):
    tenant, member = accounts
    student = member("student", Role.STUDENT)
    finance = member("finance", Role.ADMIN, "manage_award_lifecycle")
    app = make_application(tenant, student, ApplicationStatus.FINAL_AWARDED)
    ScholarPassport.objects.create(application=app, academic_cycle="fixture", awarded_benefit="Test award")
    path = f"/api/v1/applications/{app.pk}/award/"
    state = client.get(path + "offer/", **headers(student))
    assert state.json()["status"] == "OFFERED"
    args = {"kind": "SCHEDULED", "effective_on": timezone.localdate().isoformat(), "reference": "QA event"}
    assert send(client, "post", path + "milestones/", finance, args, state).status_code == 409
    accepted = send(client, "post", path + "offer/", student, {"response": "ACCEPTED"}, state)
    assert accepted.status_code == 200
    assert send(client, "post", path + "milestones/", finance, {**args, "kind": "RECONCILED"}, accepted).status_code == 409
    tracked = send(client, "post", path + "milestones/", finance, args, accepted)
    assert tracked.status_code == 201
    assert "reference" not in client.get(path + "milestones/", **headers(student)).json()["results"][0]


def test_assigned_review_escalation_blocks_committee_until_independent_resolution(client, accounts):
    tenant, member = accounts
    actor = member("reviewer", Role.REVIEWER)
    officer = member("resolver", Role.ADMIN, "resolve_review_escalation")
    applicant = member("applicant", Role.STUDENT)
    app = make_application(tenant, applicant, ApplicationStatus.UNDER_REVIEW)
    app.assigned_reviewer, app.policy_snapshot, app.rule_engine_result = actor, {"version": "synthetic"}, "ELIGIBLE"
    app.save()
    app.committee_members.set([member("panel-a", Role.COMMITTEE), member("panel-b", Role.COMMITTEE)])
    root = f"/api/v1/applications/{app.pk}/review-escalations/"
    status = client.get(root, **headers(actor))
    opened = send(client, "post", root, actor, {"category": "DOCUMENT_MISMATCH", "explanation": "Synthetic discrepancy."}, status)
    assert opened.status_code == 201
    vote_path = f"/api/v1/reviewer/cases/{app.pk}/decision/"
    state = {"status": "COMMITTEE_REVIEW", "remarks": "Evidence reviewed."}
    assert send(client, "post", vote_path, actor, state, opened).status_code == 409
    queue = client.get("/api/v1/admin/review-escalations/", **headers(officer)).json()
    assert queue["count"] == 1 and queue["results"][0]["id"] == opened.json()["id"]
    resolved = send(client, "post", root + f"{opened.json()['id']}/resolution/", officer, {"resolution": "Checked source."}, opened)
    assert resolved.status_code == 200 and resolved.json()["resolvedAt"]
    assert send(client, "post", vote_path, actor, state, resolved).status_code == 200


def test_deadline_reminders_require_opt_in_and_do_not_queue_twice(client, accounts):
    tenant, member = accounts
    learner = member("learner", Role.STUDENT)
    app = make_application(tenant, learner)
    app.scheme.deadline = timezone.localdate() + timedelta(days=2)
    app.scheme.save(update_fields=["deadline"])
    path = "/api/v1/support/preferences/"
    initial = client.get(path, **headers(learner))
    assert initial.json()["reminders"] is False
    call_command("queue_deadline_reminders")
    assert not EmailOutbox.objects.filter(template_name="deadline_reminder").exists()
    updated = send(client, "put", path, learner, {
        "locale": "en", "font_scale": 100, "reduced_motion": False, "reminders": True, "personalization": False,
    }, initial)
    assert updated.status_code == 200
    call_command("queue_deadline_reminders")
    call_command("queue_deadline_reminders")
    assert EmailOutbox.objects.filter(to_email=learner.email, template_name="deadline_reminder").count() == 1
