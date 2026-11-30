from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import Client, override_settings
from django.utils import timezone

from apps.committees.models import ApplicationAppeal, CommitteeVote, ScholarPassport
from apps.documents.models import Application, ApplicationStatus, DocumentType
from apps.documents.workflow import capture_policy
from apps.evaluations.models import EvaluationRecord, RankingRun, SchemePolicy
from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import Role, User
from apps.schemes.models import ScholarshipScheme


SETTINGS = {"AUTH_JWT_SECRET": "policy-test-secret", "OIDC_REQUIRED_ACR": "policy-test-acr"}


def headers(user, response=None, key=None):
    token = encode_hs256_jwt(user, SETTINGS["AUTH_JWT_SECRET"], acr=SETTINGS["OIDC_REQUIRED_ACR"])
    result = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    if response is not None:
        result["HTTP_IF_MATCH"] = response.headers["ETag"]
    if key is not None:
        result["HTTP_IDEMPOTENCY_KEY"] = key
    return result


def post(client, route, actor, data, response=None, key=None):
    return client.post(route, data, content_type="application/json", **headers(actor, response, key))


@pytest.fixture
def institution():
    def member(name, role, tenant="test-institution", permission=None):
        person = User.objects.create_user(
            email=f"{name}@example.test", role=role, full_name=name, tenant_id=tenant,
        )
        if permission:
            person.user_permissions.add(Permission.objects.get(codename=permission))
        return person

    scheme = ScholarshipScheme.objects.create(
        code="test-merit", title="Test Merit Award", publisher="Test Institution", category="Merit",
        deadline=timezone.localdate() + timedelta(days=1), quota_seats=1,
    )
    return scheme, member


def draft_data(**overrides):
    return {
        "source_reference": "SYNTHETIC policy test fixture",
        "definition": {
            "eligibility": {"all": [
                {"field": "percentage", "op": "gte", "value": "75"},
                {"any": [
                    {"field": "category_code", "op": "eq", "value": "GENERAL"},
                    {"field": "annual_income", "op": "lte", "value": 50_000},
                ]},
            ]},
            "merit": {"percentage": 100}, "tie_break": ["annual_income"],
            "quota": {"GENERAL": 1}, "quorum": 2, "appeal_days": 14, **overrides,
        },
    }


def simulation_data():
    return {"cases": [
        {"inputs": {"percentage": 75, "annual_income": 49_000}, "expected": "ELIGIBLE"},
        {"inputs": {"percentage": "74.99", "category_code": "GENERAL"}, "expected": "INELIGIBLE"},
        {"inputs": {"percentage": 75}, "expected": "REVIEW_REQUIRED"},
    ]}


def publish(client, policy_url, approver):
    approved = post(client, policy_url + "transition/", approver, {"action": "APPROVE", "reason": "Policy verified."})
    assert approved.status_code == 200, approved.json()
    published = post(client, policy_url + "transition/", approver, {"action": "PUBLISH"})
    assert published.status_code == 200, published.json()
    assert published.json()["status"] == "PUBLISHED"


def reviewed_case(client, scheme, student, reviewer, admin, panel, percentage, income):
    create = post(client, "/api/v1/applications/", student, {"scheme_code": scheme.code, "submit": True})
    assert create.status_code == 201, create.json()
    case_id = create.json()["id"]
    route = f"/api/v1/applications/{case_id}/"
    assign = client.put(route + "assignment/", {
        "reviewer_id": str(reviewer.id), "committee_member_ids": [str(person.id) for person in panel],
    }, content_type="application/json", **headers(admin, create))
    assert assign.status_code == 200, assign.json()
    for doc_type, field, value in [
        (DocumentType.MARKSHEET_12TH, "percentage", percentage),
        (DocumentType.INCOME_CERTIFICATE, "annual_income", income),
    ]:
        upload = client.post("/api/v1/documents/upload/", {
            "application_id": case_id, "doc_type": doc_type,
            "file": SimpleUploadedFile("record.pdf", b"%PDF-1.4 fixture", content_type="application/pdf"),
        }, **headers(student))
        assert upload.status_code == 202, upload.json()
        doc_id = upload.json()["document"]["id"]
        manual = post(client, f"/api/v1/reviewer/documents/{doc_id}/fields/", reviewer, {
            "field_name": field, "value": str(value), "rationale": "Compared with the supplied record.",
        })
        assert manual.status_code == 201, manual.json()
    referred = post(client, f"/api/v1/reviewer/cases/{case_id}/decision/", reviewer, {
        "status": "COMMITTEE_REVIEW", "remarks": "Reviewed the source fields.",
    })
    assert referred.status_code == 200, referred.json()
    return case_id, route, referred


@pytest.mark.django_db
@override_settings(**SETTINGS)
def test_policy_governance_rejects_failed_evidence_and_cross_tenant_access(client, institution):
    scheme, member = institution
    author = member("author", Role.ADMIN, permission="approve_scheme_policy")
    approver = member("approver", Role.ADMIN, permission="approve_scheme_policy")
    ordinary = member("administrator", Role.ADMIN)
    outsider = member("outsider", Role.ADMIN, tenant="other", permission="approve_scheme_policy")
    collection = f"/api/v1/schemes/{scheme.code}/policies/"
    assert client.get(collection).status_code == 401
    invalid = post(client, collection, author, draft_data(quota={"GENERAL": 2}))
    assert invalid.status_code == 400
    created = post(client, collection, author, draft_data(), key="new-policy")
    assert created.status_code == 201, created.json()
    route = created.headers["Location"]
    assert post(client, collection, author, draft_data(), key="new-policy").headers["Location"] == route
    assert post(client, collection, author, draft_data(appeal_days=7), key="new-policy").status_code == 409
    assert client.get(route, **headers(outsider)).status_code == 404
    approval = {"action": "APPROVE", "reason": "Reviewed independent evidence."}
    assert post(client, route + "transition/", approver, approval).status_code == 409
    assert post(client, route + "transition/", ordinary, approval).status_code == 403
    cases = simulation_data()
    cases["cases"][2]["expected"] = "ELIGIBLE"
    failed = post(client, route + "simulations/", author, cases)
    assert failed.status_code == 201 and failed.json()["passed"] is False
    assert post(client, route + "transition/", approver, approval).status_code == 409
    passed = post(client, route + "simulations/", author, simulation_data())
    assert passed.status_code == 201 and passed.json()["passed"] is True
    assert client.get(passed.headers["Location"], **headers(author)).json() == passed.json()
    assert "cases" not in client.get(route + "simulations/", **headers(author)).json()["results"][0]
    assert post(client, route + "transition/", author, approval).status_code == 403
    assert EvaluationRecord.objects.count() == 0
    publish(client, route, approver)
    assert post(client, route + "simulations/", author, simulation_data()).status_code == 409
    assert post(client, route + "ranking/", author, {}).status_code == 409


@pytest.mark.django_db
@override_settings(REQUIRE_APPROVED_SCHEME_POLICY=True, **SETTINGS)
def test_production_requires_an_approved_policy_for_new_submissions(client, institution):
    scheme, member = institution
    student = member("student", Role.STUDENT)
    draft = post(client, "/api/v1/applications/", student, {"scheme_code": scheme.code})
    assert draft.status_code == 201
    route = f"/api/v1/applications/{draft.json()['id']}/submit/"
    submit = post(client, route, student, {}, draft)
    assert submit.status_code == 409
    assert Application.objects.get().status == ApplicationStatus.DRAFT
    assert EvaluationRecord.objects.count() == 0


@pytest.mark.parametrize("percentage, unresolved, reason", [
    ("95", "HOLD", "TIE_AT_QUOTA_BOUNDARY"),
    (None, "HOLD", "UNRESOLVED_CASE_HOLDS_BUCKET"),
    (None, "EXCLUDE", None),
])
@pytest.mark.django_db
@override_settings(**SETTINGS)
def test_merit_conflicts_are_explicit_and_do_not_consume_seats(client, institution, percentage, unresolved, reason):
    scheme, member = institution
    author = member("author", Role.ADMIN)
    approver = member("approver", Role.ADMIN, permission="approve_scheme_policy")
    collection = f"/api/v1/schemes/{scheme.code}/policies/"
    route = post(client, collection, author, draft_data(tie_break=[], unresolved=unresolved)).headers["Location"]
    assert post(client, route + "simulations/", author, simulation_data()).status_code == 201
    publish(client, route, approver)
    policy = SchemePolicy.objects.get()
    reviewer = member("reviewer", Role.REVIEWER)
    panel = [member(f"panel-{index}", Role.COMMITTEE) for index in range(2)]
    incomplete_route = None
    for name, score in (("first", "95"), ("second", percentage)):
        app = Application.objects.create(
            applicant=member(name, Role.STUDENT), scheme=scheme,
            status=ApplicationStatus.COMMITTEE_REVIEW if score else ApplicationStatus.NEEDS_REUPLOAD,
            rule_engine_result="ELIGIBLE" if score else "REVIEW_REQUIRED", assigned_reviewer=reviewer,
            policy_snapshot=capture_policy(scheme, author.tenant_id), submitted_at=timezone.now(),
        )
        app.committee_members.set(panel)
        EvaluationRecord.objects.create(
            application=app, result="ELIGIBLE" if score else "REVIEW_REQUIRED",
            checks_json={"policy_version": str(policy.pk)},
            input_snapshot={"inputs": {"percentage": score, "category_code": None, "annual_income": None}},
        )
        if score is None:
            incomplete_route = f"/api/v1/reviewer/cases/{app.pk}/decision/"
    close_incomplete = {"status": "COMMITTEE_REVIEW", "remarks": "Requested evidence did not arrive.", "close_incomplete": True}
    if incomplete_route:
        assert post(client, incomplete_route, reviewer, close_incomplete).status_code == 409
    ScholarshipScheme.objects.filter(pk=scheme.pk).update(deadline=timezone.localdate() - timedelta(days=1))
    if incomplete_route:
        assert post(client, route + "ranking/", author, {}).status_code == 409
        assert post(client, incomplete_route, reviewer, close_incomplete).status_code == 200
    sealed = post(client, route + "ranking/", author, {})
    assert sealed.status_code == 201, sealed.json()
    bucket = sealed.json()["summary"]["buckets"]["GENERAL"]
    assert bucket["unallocated"] == int(reason is not None)
    entries = client.get(route + "ranking/entries/", **headers(author)).json()["results"]
    assert entries[0]["evidence"].get("reason") == reason
    assert entries[0]["allocation"] == ("EXCEPTION" if reason else "PROVISIONAL")


@pytest.mark.django_db(transaction=True)
@override_settings(**SETTINGS)
def test_ranked_award_and_appeal_retain_original_decision(client, institution):
    scheme, member = institution
    author = member("author", Role.ADMIN)
    approver = member("approver", Role.ADMIN, permission="approve_scheme_policy")
    resolver = member("resolver", Role.ADMIN, permission="resolve_application_appeal")
    reviewer = member("reviewer", Role.REVIEWER)
    first_panel = [member(f"first-{index}", Role.COMMITTEE) for index in range(2)]
    second_panel = [member(f"second-{index}", Role.COMMITTEE) for index in range(2)]
    winner = member("winner", Role.STUDENT)
    waitlisted = member("waitlisted", Role.STUDENT)
    policy_url = post(client, f"/api/v1/schemes/{scheme.code}/policies/", author, draft_data()).headers["Location"]
    assert post(client, policy_url + "simulations/", author, simulation_data()).status_code == 201
    publish(client, policy_url, approver)
    app_id, route, referred = reviewed_case(client, scheme, winner, reviewer, author, first_panel, 100, 24_000)
    other_id, other_route, other_referred = reviewed_case(client, scheme, waitlisted, reviewer, author, first_panel, 100, 30_000)
    evidence = EvaluationRecord.objects.filter(application_id=app_id).first()
    evaluations = client.get(route + "evaluations/", **headers(first_panel[0]))
    assert evaluations.status_code == 200 and evaluations.json()["results"][0]["id"] == str(evidence.id)
    reproduction = client.get(route + f"evaluations/{evidence.id}/reproduction/", **headers(first_panel[0]))
    assert reproduction.status_code == 200 and reproduction.json()["matches"] is True
    assert len(reproduction.json()["provenance"]) == 2

    vote_route = f"/api/v1/committee/cases/{app_id}/vote/"
    approve = {"decision": "APPROVE", "remarks": "Reviewed signed-off evidence.", "no_conflict": True}
    assert post(client, vote_route, first_panel[0], approve, referred).status_code == 409
    ScholarshipScheme.objects.filter(pk=scheme.pk).update(deadline=timezone.localdate() - timedelta(days=1))
    def seal():
        try:
            return post(Client(), policy_url + "ranking/", author, {})
        finally:
            connections.close_all()

    if connection.vendor == "postgresql":
        with ThreadPoolExecutor(2) as executor:
            attempts = list(executor.map(lambda _: seal(), range(2)))
        replay, ranking = sorted(attempts, key=lambda response: response.status_code)
    else:
        ranking = post(client, policy_url + "ranking/", author, {})
        replay = post(client, policy_url + "ranking/", author, {})
    assert ranking.status_code == 201, ranking.json()
    assert replay.status_code == 200 and replay.json()["id"] == ranking.json()["id"]
    assert RankingRun.objects.count() == 1
    entries = client.get(policy_url + "ranking/entries/", **headers(author)).json()["results"]
    assert [(entry["applicationId"], entry["score"], entry["allocation"]) for entry in entries] == [
        (app_id, "100.000000", "PROVISIONAL"), (other_id, "100.000000", "WAITLISTED"),
    ]
    assert client.get(other_route + "decision-context/", **headers(winner)).status_code == 404
    own = client.get(route + "decision-context/", **headers(winner)).json()
    assert own["lastDecision"] is None and own["allocation"]["status"] == "PROVISIONAL"

    blocked = post(client, f"/api/v1/committee/cases/{other_id}/vote/", first_panel[0], approve, other_referred)
    assert blocked.status_code == 409
    assert post(client, vote_route, first_panel[0], approve).status_code == 428
    reject = {"decision": "REJECT", "remarks": "Recorded justification.", "no_conflict": True}
    assert post(client, vote_route, first_panel[0], reject, referred).status_code == 400
    reject["override_basis"] = "Fixture policy exception clause"
    first = post(client, vote_route, first_panel[0], reject, referred)
    assert first.status_code == 200 and first.json()["status"] == ApplicationStatus.COMMITTEE_REVIEW
    second = post(client, vote_route, first_panel[1], reject, first)
    assert second.status_code == 200 and second.json()["status"] == ApplicationStatus.FINAL_NOT_AWARDED

    context = client.get(route + "decision-context/", **headers(winner))
    original = context.json()["lastDecision"]["id"]
    appeal = post(client, route + "appeal/", winner, {"reason": "The prior exception criterion was misapplied."}, context)
    assert appeal.status_code == 201 and appeal.json()["decisionId"] == original
    assert client.get("/api/v1/committee/appeals/", **headers(author)).status_code == 403
    queue = client.get("/api/v1/committee/appeals/", **headers(resolver))
    assert queue.json()["results"] == [appeal.json()]
    resolution = {"status": "REOPENED", "resolution": "An independent panel will review the same evidence."}
    resolution["committee_member_ids"] = [str(person.pk) for person in first_panel]
    assert post(client, route + "appeal/resolution/", author, resolution, appeal).status_code == 403
    assert post(client, route + "appeal/resolution/", resolver, resolution, appeal).status_code == 400
    resolution["committee_member_ids"] = [str(person.pk) for person in second_panel]
    reopened = post(client, route + "appeal/resolution/", resolver, resolution, appeal)
    assert reopened.status_code == 200 and reopened.json()["status"] == "REOPENED"
    assert post(client, vote_route, first_panel[0], approve, reopened).status_code == 404
    first = post(client, vote_route, second_panel[0], approve, reopened)
    assert first.status_code == 200 and first.json()["committeeRound"] == 2
    assert post(client, vote_route, second_panel[1], approve, reopened).status_code == 412
    final = post(client, vote_route, second_panel[1], approve, first)
    assert final.status_code == 200 and final.json()["status"] == ApplicationStatus.FINAL_AWARDED
    assert CommitteeVote.objects.filter(application_id=app_id, round_number=1).count() == 2
    assert str(ApplicationAppeal.objects.get(application_id=app_id).decision_event_id) == original
    assert ScholarPassport.objects.filter(application_id=app_id).count() == 1
