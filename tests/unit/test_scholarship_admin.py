from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.identity.models import Role, User
from apps.institutions.models import Institution, InstitutionEvent, SchemeChange
from apps.institutions.operations import revision
from apps.schemes.models import ScholarshipScheme


pytestmark = pytest.mark.django_db
PREFIX = "admin:schemes_scholarshipscheme"


def scholarship_form(today):
    return {
        "code": "merit-award",
        "title": "Campus Merit Award",
        "publisher": "Test Institution",
        "publisher_type": "University",
        "trust_label": "Institutional listing",
        "category": "Merit",
        "education_level": "Undergraduate",
        "location": "Punjab, India",
        "description": "Support for qualifying applicants.",
        "benefit_summary": "Partial tuition waiver",
        "benefit_percentage": "35.50",
        "min_percentage": "82.25",
        "max_annual_income": "240000",
        "requires_income_cert": "on",
        "quota_seats": "25",
        "tags": "merit, undergraduate",
        "academic_cycle": "test-cycle",
        "deadline": (today + timedelta(days=45)).isoformat(),
        "effective_on": today.isoformat(),
        "is_active": "on",
    }


def test_scholarship_admin_creates_reviews_publishes_and_proposes_edits():
    tenant = Institution.objects.create(pk="admin-workspace", name="Test Institution")
    author = User.objects.create_superuser(email="author@example.test", tenant_id=tenant.pk)
    approver = User.objects.create_superuser(email="approver@example.test", tenant_id=tenant.pk)
    outsider = User.objects.create_superuser(email="outsider@example.test", tenant_id="lpu-main")
    client = Client(enforce_csrf_checks=True)
    client.force_login(author)

    assert b"Open scholarship workspace" in client.get(reverse("admin:index")).content
    add_url = reverse(f"{PREFIX}_add")
    assert b"Add an academic cycle first" in client.get(add_url).content
    cycle_url = reverse(f"{PREFIX}_add_cycle") + "?next=scholarship"
    assert client.get(cycle_url).status_code == 200
    today = timezone.localdate()
    cycle_form = {
        "code": "test-cycle",
        "starts_on": today.isoformat(),
        "ends_on": (today + timedelta(days=60)).isoformat(),
    }
    assert client.post(cycle_url, cycle_form).status_code == 403

    def post(url, data):
        return client.post(url, {**data, "csrfmiddlewaretoken": client.cookies["csrftoken"].value})

    assert post(cycle_url, cycle_form).headers["Location"] == add_url
    assert b"Minimum academic percentage" in client.get(add_url).content
    fields = scholarship_form(today)
    submitted = post(add_url, fields)
    assert submitted.status_code == 302, submitted.content.decode()
    proposal = SchemeChange.objects.get(target_code=fields["code"])
    proposal_url = submitted.headers["Location"]
    assert b"Awaiting review" in client.get(proposal_url).content
    assert not ScholarshipScheme.objects.filter(code=fields["code"]).exists()
    decision = {"action": "APPROVE", "reason": "Checked award rules against the circular.", "revision": revision(proposal)}
    assert post(proposal_url, decision).status_code == 403

    client.force_login(outsider)
    assert client.get(proposal_url).status_code == 404

    client.force_login(approver)
    queue = client.get(reverse(f"{PREFIX}_changelist") + "?tab=review")
    assert b"Campus Merit Award" in queue.content
    page = client.get(proposal_url)
    assert b'value="APPROVE"' in page.content
    assert post(proposal_url, decision).status_code == 302
    assert not ScholarshipScheme.objects.filter(code=fields["code"]).exists()
    proposal.refresh_from_db()
    assert post(proposal_url, {**decision, "action": "APPLY"}).status_code == 412
    assert post(proposal_url, {**decision, "action": "APPLY", "revision": revision(proposal)}).status_code == 302
    listing = ScholarshipScheme.objects.get(code=fields["code"])
    assert listing.benefit_percentage == Decimal("35.50")
    assert listing.min_percentage == Decimal("82.25")
    assert listing.requires_income_cert
    assert listing.tags == ["merit", "undergraduate"]
    public = client.get(f"/api/v1/schemes/{listing.code}/")
    assert public.status_code == 200
    assert public.json()["minPercentage"] == 82.25
    assert b"Published" in client.get(proposal_url).content
    assert InstitutionEvent.objects.filter(resource_id=str(proposal.pk)).count() == 3

    client.force_login(author)
    assert b"Propose changes" in client.get(reverse(f"{PREFIX}_change", args=[listing.pk])).content
    revise_url = reverse(f"{PREFIX}_revise", args=[listing.pk])
    edit_page = client.get(revise_url)
    assert edit_page.status_code == 200
    assert f'value="{listing.deadline.isoformat()}"'.encode() in edit_page.content
    update = post(revise_url, {**fields, "title": "Revised Award", "revision": revision(listing)})
    assert update.status_code == 302
    assert b"Changes compared with the current listing" in client.get(update.headers["Location"]).content
    listing.refresh_from_db()
    assert listing.title == fields["title"]

    client.force_login(approver)
    replacement = SchemeChange.objects.get(target_code=listing.code, base_revision__isnull=False)
    assert client.get(update.headers["Location"]).status_code == 200
    assert post(update.headers["Location"], {
        "action": "REJECT", "reason": "The published title is already correct.", "revision": revision(replacement),
    }).status_code == 302
    replacement.refresh_from_db()
    assert replacement.status == SchemeChange.Status.REJECTED


def test_read_only_staff_cannot_create_a_scholarship(client):
    staff = User.objects.create_user(email="view-only@example.test", role=Role.ADMIN, is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_scholarshipscheme"))
    client.force_login(staff)
    assert client.get(reverse(f"{PREFIX}_changelist")).status_code == 200
    assert client.get(reverse(f"{PREFIX}_add")).status_code == 403
    assert client.get(reverse(f"{PREFIX}_add_cycle")).status_code == 403
