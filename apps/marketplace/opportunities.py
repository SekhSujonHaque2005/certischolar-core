"""Moderated listings, public discovery and applicant shortlists."""

from django.conf import settings
from django.db import transaction
from django.db.models import CharField, F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Cast
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.workflow import command, complete_command, declared_values
from apps.identity.authentication import require_roles
from apps.identity.models import OnboardingVerification, Role
from apps.institutions.operations import audit, date_value, institution, require_permission, require_revision, resource
from apps.schemes.validators import (
    normalize_custom_steps, normalize_required_documents, normalize_string_list, validate_scheme_image_url,
)
from apps.schemes.views import public_schemes
from certischolar.api import APIError, json_object, page, text_value

from .agencies import authority_current, host_matches, https_url, require_attachment
from .models import AgencyEvidence, Opportunity, OpportunityComplaint, OpportunityShortlist, OpportunityVersion, PublisherAgency

MODERATE = "marketplace.moderate_opportunity"
TEXT_FIELDS = {
    "title": 200, "category": 64, "education_level": 80, "location": 120, "description": 3000,
    "benefit": 200, "application_url": 500, "authority_reference": 200,
}
EXTRA_FIELDS = {
    "image_url", "tags", "quota_seats", "is_renewable",
    "required_documents", "selection_stages", "target_audience", "custom_steps",
}
INPUT_FIELDS = {*TEXT_FIELDS, "deadline", "minimum_percentage", "maximum_income", *EXTRA_FIELDS}
STATUS = OpportunityVersion.Status


def agency_scope(request):
    tenant = institution(request)
    rows = PublisherAgency.objects.filter(institution=tenant)
    if request.portal_user.role == Role.AGENCY:
        return rows.filter(owner=request.portal_user)
    require_permission(request.portal_user, MODERATE)
    return rows


def verify_application_domain(agency, url):
    _, host = https_url(url)
    _, agency_host = https_url(agency.website)
    if not host_matches(host, agency_host.removeprefix("www.")):
        raise APIError(400, "Applications must link to the agency's verified website domain.")


def listing_values(agency, data):
    values = {key: text_value(data, key, size, required=True) for key, size in TEXT_FIELDS.items()}
    verify_application_domain(agency, values["application_url"])
    deadline = date_value(data.get("deadline"), "deadline")
    if deadline < timezone.localdate():
        raise APIError(400, "The listing deadline must be today or later.")
    thresholds = declared_values({
        "declared_percentage": data.get("minimum_percentage"),
        "declared_annual_income": data.get("maximum_income"),
    })
    extra = {}
    if "image_url" in data:
        extra["image_url"] = validate_scheme_image_url(data["image_url"])
    if "tags" in data:
        extra["tags"] = normalize_string_list(data["tags"], field="tags", max_items=16, item_limit=40)
    if "quota_seats" in data:
        seats = data["quota_seats"]
        if seats is not None and (type(seats) is not int or not 1 <= seats <= 100_000):
            raise APIError(400, "quota_seats must be an integer between 1 and 100000.")
        extra["quota_seats"] = seats
    if "is_renewable" in data:
        if type(data["is_renewable"]) is not bool:
            raise APIError(400, "is_renewable must be a boolean.")
        extra["is_renewable"] = data["is_renewable"]
    if "required_documents" in data:
        extra["required_documents"] = normalize_required_documents(data["required_documents"])
    if "selection_stages" in data:
        extra["selection_stages"] = normalize_string_list(data["selection_stages"], field="selection_stages", max_items=10, item_limit=140)
    if "target_audience" in data:
        extra["target_audience"] = normalize_string_list(data["target_audience"], field="target_audience", max_items=10, item_limit=140)
    if "custom_steps" in data:
        extra["custom_steps"] = normalize_custom_steps(data["custom_steps"])
    return {
        **values, "deadline": deadline, "minimum_percentage": thresholds["declared_percentage"],
        "maximum_income": thresholds["declared_annual_income"], **extra,
    }


def public_data(row):
    return {
        "id": str(row.opportunity_id), "versionId": str(row.pk), "version": row.version,
        "sourceType": "AGENCY",
        "trustLabel": "Verified Partner Listing",
        "publisher": row.opportunity.agency.name, "title": row.title, "category": row.category,
        "educationLevel": row.education_level, "location": row.location, "description": row.description,
        "benefit": row.benefit, "applicationUrl": row.application_url, "deadline": row.deadline.isoformat(),
        "isOpen": row.status == STATUS.PUBLISHED and row.deadline >= timezone.localdate(),
        "minimumPercentage": str(row.minimum_percentage) if row.minimum_percentage is not None else None,
        "maximumIncome": row.maximum_income,
        "imageUrl": row.image_url or None,
        "tags": row.tags if isinstance(row.tags, list) else [],
        "quotaSeats": row.quota_seats,
        "isRenewable": row.is_renewable,
        "requiredDocuments": row.required_documents if isinstance(row.required_documents, list) else [],
        "selectionStages": row.selection_stages if isinstance(row.selection_stages, list) else [],
        "targetAudience": row.target_audience if isinstance(row.target_audience, list) else [],
        "customSteps": row.custom_steps if isinstance(row.custom_steps, list) else [],
    }


def private_data(row):
    return {
        **public_data(row), "status": row.status, "authorityReference": row.authority_reference,
        "highRisk": row.high_risk, "publisherId": str(row.opportunity.agency_id),
        "approvedBy": str(row.approved_by_id) if row.approved_by_id else None, "updatedAt": row.updated_at.isoformat(),
    }


def published():
    today = timezone.localdate()
    rows = OpportunityVersion.objects.filter(
        status=STATUS.PUBLISHED, deadline__gte=today, opportunity__agency__status=PublisherAgency.Status.VERIFIED,
        opportunity__agency__expires_on__gte=today, opportunity__agency__owner__is_active=True,
        opportunity__agency__institution__active=True,
    ).select_related("opportunity__agency")
    return rows if settings.DEBUG else rows.filter(opportunity__agency__institution__sandbox_only=False)


def listing_row(request, opportunity_id, *, lock=False):
    agencies = agency_scope(request)
    rows = Opportunity.objects.filter(agency__in=agencies).select_related("agency")
    if lock:
        # Keep agency, opportunity and individual version locks in this order.
        agency_id = get_object_or_404(rows.only("agency_id").select_related(None), pk=opportunity_id).agency_id
        get_object_or_404(agencies.select_for_update(), pk=agency_id)
        rows = rows.select_for_update(of=("self",))
    return get_object_or_404(rows, pk=opportunity_id)


def _require_owner_verified(user):
    if not getattr(settings, "ONBOARDING_VERIFICATION_REQUIRED", True):
        return
    onboarding = OnboardingVerification.objects.filter(user=user).first()
    if onboarding is not None:
        if not onboarding.is_verified:
            raise APIError(
                403,
                "Complete onboarding identity & CSR trust verification before publishing listings.",
                code="onboarding_verification_required",
            )
    elif not getattr(settings, "TESTING", False):
        raise APIError(
            403,
            "Complete onboarding identity & CSR trust verification before publishing listings.",
            code="onboarding_verification_required",
        )


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.AGENCY, Role.ADMIN)
def agency_listings(request, agency_id):
    if request.method == "GET":
        agency = get_object_or_404(agency_scope(request), pk=agency_id)
        latest = OpportunityVersion.objects.filter(
            opportunity__agency=agency,
        ).order_by("opportunity_id", "-version")
        current = latest.filter(opportunity_id=OuterRef("opportunity_id")).values("pk")[:1]
        rows = latest.filter(pk=Subquery(current)).select_related("opportunity__agency").order_by("-updated_at", "pk")
        return page(request, rows, private_data)
    if request.portal_user.role != Role.AGENCY:
        raise APIError(403, "Only a verified agency representative can author listings.")
    _require_owner_verified(request.portal_user)
    data = json_object(request, allowed=INPUT_FIELDS)
    with transaction.atomic():
        agency = get_object_or_404(agency_scope(request).select_for_update(), pk=agency_id)
        record = command(request, "create-opportunity", {"agency": str(agency_id), **data})
        if record and record.resource_id:
            row = get_object_or_404(OpportunityVersion, pk=record.resource_id, opportunity__agency=agency)
        else:
            if not authority_current(agency):
                raise APIError(409, "This agency needs current verification before authoring listings.")
            opp = Opportunity.objects.create(agency=agency)
            row = OpportunityVersion.objects.create(opportunity=opp, **listing_values(agency, data))
            audit(request, "opportunity.created", opp.pk, versionId=str(row.pk))
            complete_command(record, row.pk)
    return resource(row, private_data, status=201,
                    location=f"/api/v1/agencies/listings/{row.opportunity_id}/versions/{row.pk}/")


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.AGENCY, Role.ADMIN)
def listing_versions(request, opportunity_id):
    if request.method == "GET":
        opp = listing_row(request, opportunity_id)
        return page(request, opp.versions.select_related("opportunity__agency"), private_data)
    if request.portal_user.role != Role.AGENCY:
        raise APIError(403, "Only the agency representative can propose new content.")
    data = json_object(request, allowed=INPUT_FIELDS)
    with transaction.atomic():
        opp = listing_row(request, opportunity_id, lock=True)
        record = command(request, "new-opportunity-version", {"opportunity": str(opp.pk), **data})
        if record and record.resource_id:
            row = get_object_or_404(opp.versions, pk=record.resource_id)
        else:
            if not authority_current(opp.agency):
                raise APIError(409, "This agency needs current verification.")
            latest = opp.versions.first()
            require_revision(request, latest)
            if latest.status in {STATUS.SUBMITTED, STATUS.APPROVED}:
                raise APIError(409, "The current proposal is awaiting a moderation decision.")
            values = listing_values(opp.agency, data)
            if latest.status == STATUS.DRAFT:
                latest.status = STATUS.SUPERSEDED
                latest.save(update_fields=["status", "updated_at"])
            row = opp.versions.create(version=latest.version + 1, **values)
            audit(request, "opportunity.version_created", opp.pk, versionId=str(row.pk), version=row.version)
            complete_command(record, row.pk)
    return resource(row, private_data, status=201,
                    location=f"/api/v1/agencies/listings/{row.opportunity_id}/versions/{row.pk}/")


@require_GET
@require_roles(Role.AGENCY, Role.ADMIN)
def listing_version(request, opportunity_id, version_id):
    opp = listing_row(request, opportunity_id)
    return resource(get_object_or_404(opp.versions.select_related("opportunity__agency"), pk=version_id), private_data)


def moderate(request, opp, row, action, risk):
    actor = request.portal_user
    if actor.pk == opp.agency.owner_id:
        raise APIError(403, "An independent moderator is required.")
    if action in {"APPROVE", "REJECT", "REQUEST_CHANGES"} and row.status == STATUS.SUBMITTED:
        row.status = {"APPROVE": STATUS.APPROVED, "REJECT": STATUS.REJECTED, "REQUEST_CHANGES": STATUS.NEEDS_CHANGES}[action]
        if action == "APPROVE":
            row.approved_by = actor
            row.high_risk = risk
    elif action == "PUBLISH" and row.status == STATUS.APPROVED:
        if row.high_risk and row.approved_by_id == actor.pk:
            raise APIError(403, "A second moderator must release a high-risk listing.")
        if not authority_current(opp.agency) or row.deadline < timezone.localdate():
            raise APIError(409, "Publishing requires current agency authority and an open deadline.")
        verify_application_domain(opp.agency, row.application_url)
        require_attachment(opp.agency, row.authority_reference, AgencyEvidence.Kind.LISTING)
        if opp.versions.filter(version__gt=row.version).exists():
            raise APIError(409, "Only the latest approved proposal can be published.")
        opp.versions.filter(status=STATUS.PUBLISHED).update(status=STATUS.SUPERSEDED, updated_at=timezone.now())
        row.status, row.published_at = STATUS.PUBLISHED, timezone.now()
    elif action == "SUSPEND" and row.status == STATUS.PUBLISHED:
        row.status = STATUS.SUSPENDED
    else:
        raise APIError(409, "That moderation transition is unavailable.")


@csrf_exempt
@require_POST
@require_roles(Role.AGENCY, Role.ADMIN)
def listing_transition(request, opportunity_id, version_id):
    data = json_object(request, allowed={"action", "reason", "high_risk"})
    action = text_value(data, "action", 20, required=True)
    reason = text_value(data, "reason", 500, required=True)
    risk = data.get("high_risk", False)
    if type(risk) is not bool or ("high_risk" in data and action != "APPROVE"):
        raise APIError(400, "high_risk can be specified on an approval.")
    with transaction.atomic():
        opp = listing_row(request, opportunity_id, lock=True)
        row = get_object_or_404(opp.versions.select_for_update(of=("self",)), pk=version_id)
        record = command(request, "listing-transition", {"version": str(row.pk), **data})
        if record and record.resource_id:
            return resource(row, private_data)
        require_revision(request, row)
        if request.portal_user.role == Role.AGENCY:
            if action == "WITHDRAW" and row.status in {STATUS.DRAFT, STATUS.SUBMITTED, STATUS.APPROVED, STATUS.PUBLISHED}:
                row.status = STATUS.WITHDRAWN
            elif action == "SUBMIT" and row.status == STATUS.DRAFT and authority_current(opp.agency):
                row.status = STATUS.SUBMITTED
            else:
                raise APIError(409, "That publisher transition is unavailable.")
        else:
            moderate(request, opp, row, action, risk)
        row.save(update_fields=["status", "approved_by", "high_risk", "published_at", "updated_at"])
        audit(request, f"opportunity.{action.lower()}", opp.pk, reason=reason, versionId=str(row.pk))
        complete_command(record, row.pk)
    return resource(row, private_data)


@require_GET
@require_roles(Role.ADMIN)
def moderation_queue(request):
    rows = OpportunityVersion.objects.filter(opportunity__agency__in=agency_scope(request)).select_related("opportunity__agency")
    state = text_value(request.GET, "status", 16) or STATUS.SUBMITTED
    if state not in STATUS.values:
        raise APIError(400, "Choose a valid listing status.")
    return page(request, rows.filter(status=state).order_by("updated_at", "pk"), private_data)


@require_GET
def catalogue(request):
    rows = published().order_by("deadline", "title", "pk")
    for name in ("category", "education_level", "location"):
        if value := text_value(request.GET, name, 120):
            rows = rows.filter(**{f"{name}__iexact": value})
    if query := text_value(request.GET, "search", 150):
        rows = rows.filter(Q(title__icontains=query) | Q(description__icontains=query) | Q(opportunity__agency__name__icontains=query))
    return page(request, rows, public_data)


@require_GET
def catalogue_detail(request, opportunity_id):
    return JsonResponse(public_data(get_object_or_404(published(), opportunity_id=opportunity_id)))


@require_GET
def unified_catalogue(request):
    schemes = public_schemes().filter(deadline__gte=timezone.localdate())
    agency = published()
    for field in ("category", "education_level", "location"):
        if value := text_value(request.GET, field, 120):
            schemes = schemes.filter(**{f"{field}__iexact": value})
            agency = agency.filter(**{f"{field}__iexact": value})
    if query := text_value(request.GET, "search", 150):
        schemes = schemes.filter(Q(title__icontains=query) | Q(description__icontains=query))
        agency = agency.filter(Q(title__icontains=query) | Q(description__icontains=query))
    scheme_rows = schemes.order_by().values(
        catalogue_id=F("code"), catalogue_kind=Value("INSTITUTION", output_field=CharField()),
        catalogue_title=F("title"), catalogue_deadline=F("deadline"), catalogue_category=F("category"),
        catalogue_location=F("location"), catalogue_benefit=F("benefit_summary"),
    )
    agency_rows = agency.order_by().values(
        catalogue_id=Cast("opportunity_id", CharField()), catalogue_kind=Value("AGENCY", output_field=CharField()),
        catalogue_title=F("title"), catalogue_deadline=F("deadline"), catalogue_category=F("category"),
        catalogue_location=F("location"), catalogue_benefit=F("benefit"),
    )
    return page(request, scheme_rows.union(agency_rows, all=True).order_by(
        "catalogue_deadline", "catalogue_title", "catalogue_kind", "catalogue_id",
    ), lambda row: {
        "id": row["catalogue_id"], "kind": row["catalogue_kind"], "title": row["catalogue_title"],
        "deadline": row["catalogue_deadline"].isoformat(), "category": row["catalogue_category"],
        "location": row["catalogue_location"], "benefit": row["catalogue_benefit"],
    })


@require_GET
@require_roles(Role.STUDENT)
def shortlist(request):
    saved = OpportunityShortlist.objects.filter(student=request.portal_user).values("opportunity_id")
    rows = published().filter(opportunity_id__in=Subquery(saved)).order_by("deadline", "title", "pk")
    return page(request, rows, public_data)


@csrf_exempt
@require_http_methods(["PUT", "DELETE"])
@require_roles(Role.STUDENT)
def shortlist_entry(request, opportunity_id):
    student = request.portal_user
    if request.method == "PUT":
        row = get_object_or_404(published(), opportunity_id=opportunity_id)
        OpportunityShortlist.objects.get_or_create(student=student, opportunity_id=row.opportunity_id)
    else:
        OpportunityShortlist.objects.filter(student=student, opportunity_id=opportunity_id).delete()
    return JsonResponse({"opportunityId": str(opportunity_id), "saved": request.method == "PUT"})


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def compare_opportunity(request, opportunity_id):
    row = get_object_or_404(published(), opportunity_id=opportunity_id)
    data = declared_values(json_object(request, allowed={"declared_percentage", "declared_annual_income"}))
    rules = (
        ("MIN_PERCENTAGE", row.minimum_percentage, data.get("declared_percentage"), lambda a, b: a >= b),
        ("MAX_INCOME", row.maximum_income, data.get("declared_annual_income"), lambda a, b: a <= b),
    )
    return JsonResponse({
        "opportunityId": str(opportunity_id), "versionId": str(row.pk), "basis": "SELF_DECLARED",
        "checks": [{"rule": key, "threshold": str(limit), "passed": None if actual is None else compare(actual, limit)}
                   for key, limit, actual, compare in rules if limit is not None],
    })


def complaint_data(row):
    return {
        "id": str(row.pk), "versionId": str(row.version_id), "category": row.category, "description": row.description,
        "status": row.status, "resolution": row.resolution, "createdAt": row.created_at.isoformat(),
    }


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def file_complaint(request, opportunity_id):
    data = json_object(request, allowed={"category", "description"})
    category = text_value(data, "category", 32, required=True)
    description = text_value(data, "description", 1000, required=True)
    if category not in {"FEE_REQUEST", "FRAUD", "INACCURATE", "OTHER"}:
        raise APIError(400, "Choose a supported complaint category.")
    version = get_object_or_404(published(), opportunity_id=opportunity_id)
    row, created = OpportunityComplaint.objects.get_or_create(
        version=version, reporter=request.portal_user, defaults={"category": category, "description": description},
    )
    if not created and (row.category != category or row.description != description):
        raise APIError(409, "A complaint already exists for this listing version.")
    return resource(row, complaint_data, status=201 if created else 200)


@require_GET
@require_roles(Role.STUDENT, Role.ADMIN)
def complaints(request):
    rows = OpportunityComplaint.objects.all()
    if request.portal_user.role == Role.STUDENT:
        rows = rows.filter(reporter=request.portal_user)
    else:
        rows = rows.filter(version__opportunity__agency__in=agency_scope(request))
    return page(request, rows, complaint_data)


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_roles(Role.ADMIN)
def complaint_review(request, complaint_id):
    rows = OpportunityComplaint.objects.filter(version__opportunity__agency__in=agency_scope(request))
    if request.method == "GET":
        return resource(get_object_or_404(rows, pk=complaint_id), complaint_data)
    data = json_object(request, allowed={"status", "reason"})
    state = text_value(data, "status", 16, required=True)
    reason = text_value(data, "reason", 500, required=True)
    with transaction.atomic():
        row = get_object_or_404(rows.select_for_update(of=("self",)), pk=complaint_id)
        require_revision(request, row)
        expected = {
            OpportunityComplaint.Status.OPEN: OpportunityComplaint.Status.INVESTIGATING,
            OpportunityComplaint.Status.INVESTIGATING: OpportunityComplaint.Status.RESOLVED,
        }
        if state != expected.get(row.status):
            raise APIError(409, "Open complaints must be investigated before resolution.")
        row.status, row.resolution = state, reason
        row.save(update_fields=["status", "resolution", "updated_at"])
        audit(request, f"opportunity.complaint_{state.lower()}", row.pk, reason=reason, versionId=str(row.version_id))
    return resource(row, complaint_data)
