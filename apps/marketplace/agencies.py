"""Institution-scoped agency onboarding and authority decisions."""

import ipaddress
from uuid import UUID
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email
from django.db import transaction
from django.db.models import Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.workflow import command, complete_command
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.models import InstitutionEvent
from apps.institutions.operations import audit, date_value, institution, require_permission, require_revision, resource
from certischolar.api import APIError, json_object, page, text_value

from .models import AgencyEvidence, DonorTrust, OpportunityVersion, PublisherAgency

APPROVE_AGENCY = "marketplace.verify_agency"
FIELDS = {
    "name": 160, "registration_id": 80, "website": 500, "contact_email": 254,
    "office_address": 500, "organisation_evidence": 200, "representative_evidence": 200,
}


def https_url(value):
    try:
        URLValidator(schemes=["https"])(value)
        pieces = urlsplit(value)
        host = pieces.hostname
        if (
            not host or "." not in host or pieces.username is not None or pieces.password is not None
            or pieces.port not in {None, 443} or pieces.fragment
        ):
            raise ValueError
    except (ValidationError, ValueError):
        raise APIError(400, "Use an HTTPS URL on a named website.") from None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return value, host.lower().rstrip(".")
    raise APIError(400, "Use the official website domain.")


def host_matches(candidate, base):
    return candidate == base or candidate.endswith("." + base)


def agency_rows(request, *, lock=False):
    tenant = institution(request)
    rows = PublisherAgency.objects.filter(institution=tenant)
    if request.portal_user.role == Role.AGENCY:
        rows = rows.filter(owner=request.portal_user)
    else:
        require_permission(request.portal_user, APPROVE_AGENCY)
    return rows.select_for_update(of=("self",)) if lock else rows


def agency_data(row):
    return {
        "id": str(row.pk), "name": row.name, "registrationId": row.registration_id, "website": row.website,
        "contactEmail": row.contact_email, "officeAddress": row.office_address,
        "organisationEvidence": row.organisation_evidence, "representativeEvidence": row.representative_evidence,
        "status": row.status, "authorityCurrent": authority_current(row),
        "expiresOn": row.expires_on.isoformat() if row.expires_on else None, "updatedAt": row.updated_at.isoformat(),
    }


def authority_current(row):
    return row.status == PublisherAgency.Status.VERIFIED and bool(row.expires_on and row.expires_on >= timezone.localdate())


def require_attachment(agency, reference, kind):
    # Off-platform references remain available for the isolated synthetic test institution.
    if agency.institution.sandbox_only:
        return
    try:
        identifier = UUID(reference)
    except ValueError:
        raise APIError(400, "Use an attached authority evidence ID.") from None
    if not agency.evidence.filter(pk=identifier, kind=kind).exists():
        raise APIError(404, "The supplied authority attachment is unavailable for this agency.")


def agency_values(payload, tenant, exclude=None):
    values = {key: text_value(payload, key, size, required=True) for key, size in FIELDS.items()}
    values["registration_id"] = values["registration_id"].upper()
    values["contact_email"] = values["contact_email"].lower()
    try:
        validate_email(values["contact_email"])
    except ValidationError:
        raise APIError(400, "Use the organisation's official email address.") from None
    _, host = https_url(values["website"])
    if not host_matches(values["contact_email"].split("@")[-1], host.removeprefix("www.")):
        raise APIError(400, "Use an email address on the organisation's website domain.")
    if PublisherAgency.objects.filter(institution=tenant, registration_id=values["registration_id"]).exclude(pk=exclude).exists():
        raise APIError(409, "This organisation registration is already in use.")
    return values


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.AGENCY, Role.ADMIN)
def agency_collection(request):
    if request.method == "GET":
        return page(request, agency_rows(request), agency_data)
    if request.portal_user.role != Role.AGENCY:
        raise APIError(403, "An authorised representative account must propose the organisation.")
    data = json_object(request, allowed=FIELDS)
    with transaction.atomic():
        tenant = institution(request, lock=True)
        record = command(request, "create-agency", data)
        if record and record.resource_id:
            agency = get_object_or_404(agency_rows(request), pk=record.resource_id)
        else:
            agency = PublisherAgency.objects.create(
                institution=tenant, owner=request.portal_user, **agency_values(data, tenant),
            )
            audit(request, "agency.created", agency.pk)
            complete_command(record, agency.pk)
    return resource(agency, agency_data, status=201, location=f"/api/v1/agencies/{agency.pk}/")


@csrf_exempt
@require_http_methods(["GET", "PUT"])
@require_roles(Role.AGENCY, Role.ADMIN)
def agency_detail(request, agency_id):
    if request.method == "GET":
        return resource(get_object_or_404(agency_rows(request), pk=agency_id), agency_data)
    if request.portal_user.role != Role.AGENCY:
        raise APIError(403, "Only the representative can update the organisation evidence.")
    data = json_object(request, allowed=FIELDS)
    with transaction.atomic():
        tenant = institution(request, lock=True)
        row = get_object_or_404(agency_rows(request, lock=True), pk=agency_id)
        require_revision(request, row)
        if row.status not in {
            PublisherAgency.Status.DRAFT, PublisherAgency.Status.NEEDS_CHANGES, PublisherAgency.Status.VERIFIED,
            PublisherAgency.Status.REJECTED,
        }:
            raise APIError(409, "The organisation is awaiting review or suspended.")
        values = agency_values(data, tenant, exclude=row.pk)
        if authority_current(row) and all(getattr(row, k) == v for k, v in values.items()):
            return resource(row, agency_data)
        for key, value in values.items():
            setattr(row, key, value)
        row.status, row.expires_on, row.verified_at = PublisherAgency.Status.DRAFT, None, None
        row.save(update_fields=[*values, "status", "expires_on", "verified_at", "updated_at"])
        OpportunityVersion.objects.filter(opportunity__agency=row, status=OpportunityVersion.Status.PUBLISHED).update(
            status=OpportunityVersion.Status.SUSPENDED, updated_at=timezone.now(),
        )
        audit(request, "agency.evidence_replaced", row.pk)
    return resource(row, agency_data)


@csrf_exempt
@require_POST
@require_roles(Role.AGENCY, Role.ADMIN)
def agency_transition(request, agency_id):
    data = json_object(request, allowed={"action", "reason", "expires_on", "organisation_verified", "representative_verified"})
    action = text_value(data, "action", 24, required=True)
    reason = text_value(data, "reason", 500, required=True)
    reviewer = request.portal_user.role == Role.ADMIN
    status = PublisherAgency.Status
    with transaction.atomic():
        row = get_object_or_404(agency_rows(request, lock=True), pk=agency_id)
        command_row = command(request, "agency-transition", {"agency": str(row.pk), **data})
        if command_row and command_row.resource_id:
            return resource(row, agency_data)
        require_revision(request, row)
        if not reviewer:
            if action != "SUBMIT" or row.status != status.DRAFT:
                raise APIError(409, "Only draft organisation evidence can be submitted.")
            row.status = status.PENDING
        else:
            if row.owner_id == request.portal_user.id:
                raise APIError(403, "An independent compliance reviewer is required.")
            if action == "SUSPEND" and row.status == status.VERIFIED:
                row.status, row.expires_on = status.SUSPENDED, None
            elif action == "REQUEST_CHANGES" and row.status in {status.PENDING, status.SUSPENDED}:
                row.status = status.NEEDS_CHANGES
            elif action == "REJECT" and row.status == status.PENDING:
                row.status = status.REJECTED
            elif action == "VERIFY" and row.status == status.PENDING:
                expiry = date_value(data.get("expires_on"), "expires_on")
                if (
                    data.get("organisation_verified") is not True or data.get("representative_verified") is not True
                    or expiry <= timezone.localdate()
                ):
                    raise APIError(400, "Verify both authorities independently and provide a future expiry date.")
                require_attachment(row, row.organisation_evidence, AgencyEvidence.Kind.ORGANISATION)
                require_attachment(row, row.representative_evidence, AgencyEvidence.Kind.REPRESENTATIVE)
                row.status, row.expires_on, row.verified_at = status.VERIFIED, expiry, timezone.now()
            else:
                raise APIError(409, "That decision is unavailable in the current state.")
        row.save(update_fields=["status", "expires_on", "verified_at", "updated_at"])
        audit(request, f"agency.{action.lower()}", row.pk, reason=reason,
              expiresOn=row.expires_on.isoformat() if row.expires_on else None)
        complete_command(command_row, row.pk)
    return resource(row, agency_data)


@require_GET
@require_roles(Role.AGENCY, Role.ADMIN)
def agency_overview(request):
    """Real PostgreSQL telemetry scoped to the authenticated CSR Agency (or tenant for Admin)."""
    agencies = agency_rows(request)
    agency_list = [agency_data(a) for a in agencies]
    versions = OpportunityVersion.objects.filter(opportunity__agency__in=agencies).select_related("opportunity__agency")
    published = versions.filter(status=OpportunityVersion.Status.PUBLISHED).count()
    approved = versions.filter(status=OpportunityVersion.Status.APPROVED).count()
    submitted = versions.filter(status=OpportunityVersion.Status.SUBMITTED).count()
    drafts = versions.filter(status=OpportunityVersion.Status.DRAFT).count()

    latest_listings = [
        {
            "id": str(v.opportunity_id),
            "versionId": str(v.pk),
            "title": v.title,
            "benefit": v.benefit,
            "deadline": v.deadline.isoformat(),
            "status": v.status,
            "publisher": v.opportunity.agency.name,
        }
        for v in versions.order_by("-updated_at", "pk")[:10]
    ]

    emails = [a["contactEmail"] for a in agency_list if a.get("contactEmail")]
    trust_filter = Q(contact_email__in=emails) if emails else Q(pk__isnull=True)
    trust_agg = DonorTrust.objects.filter(trust_filter).aggregate(budget=Sum("budget_inr"), disbursed=Sum("disbursed_inr"))

    events = [
        {
            "id": str(ev.pk),
            "kind": ev.kind,
            "reason": ev.reason,
            "createdAt": ev.created_at.isoformat(),
        }
        for ev in InstitutionEvent.objects.filter(
            institution=institution(request),
            kind__startswith="opportunity.",
        ).order_by("-created_at")[:8]
    ]

    return JsonResponse({
        "agenciesCount": len(agency_list),
        "verifiedAgenciesCount": sum(1 for a in agency_list if a["authorityCurrent"]),
        "opportunitiesCount": versions.values("opportunity_id").distinct().count(),
        "publishedCount": published,
        "approvedCount": approved,
        "submittedCount": submitted,
        "draftCount": drafts,
        "csrBudgetInr": trust_agg["budget"] or 0,
        "csrDisbursedInr": trust_agg["disbursed"] or 0,
        "agencies": agency_list,
        "listings": latest_listings,
        "recentActivity": events,
    })
