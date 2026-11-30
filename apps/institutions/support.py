"""Source-cited guidance, student preferences, casework, and legal holds."""

import re

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.models import ApplicationStatus
from apps.documents.workflow import command, complete_command, visible_applications
from apps.identity.authentication import require_roles
from apps.identity.models import Role, User
from certischolar.api import APIError, json_object, page, text_value, uuid_value

from .models import LegalHold, PolicyCircular, PolicyTranslation, StudentPreferences, SupportCase
from .operations import audit, institution, require_permission, require_revision, resource
from .policy_content import LOCALES, citation

PRIVACY_TYPES = {SupportCase.Type.ACCESS, SupportCase.Type.ERASURE, SupportCase.Type.CORRECTION}
PRIVACY_PERMISSION = "institutions.review_privacy_requests"
SUPPORT_PERMISSION = "institutions.answer_support_case"
HOLD_PERMISSION = "institutions.manage_legal_hold"


def preference_data(row):
    return {
        "locale": row.locale, "fontScale": row.font_scale, "reducedMotion": row.reduced_motion,
        "reminders": row.reminders, "personalization": row.personalization,
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
    }


@csrf_exempt
@require_http_methods(["GET", "PUT"])
@require_roles(Role.STUDENT)
def preferences(request):
    student = request.portal_user
    if request.method == "GET":
        row = StudentPreferences.objects.filter(student=student).first()
        if row is None:
            return JsonResponse(preference_data(StudentPreferences(student=student)), headers={"ETag": '"new-preferences"'})
        return resource(row, preference_data)
    data = json_object(request, allowed={"locale", "font_scale", "reduced_motion", "reminders", "personalization"})
    locale, scale = text_value(data, "locale", 5, required=True), data.get("font_scale")
    toggles = {key: data.get(key) for key in ("reduced_motion", "reminders", "personalization")}
    if locale not in LOCALES or type(scale) is not int or scale not in {100, 110, 125, 150, 175, 200}:
        raise APIError(400, "Choose a supported locale and font scale.")
    if any(type(value) is not bool for value in toggles.values()):
        raise APIError(400, "Preference toggles must be boolean.")
    with transaction.atomic():
        User.objects.select_for_update().get(pk=student.pk)
        row = StudentPreferences.objects.filter(student=student).first()
        values = {"locale": locale, "font_scale": scale, **toggles}
        if row:
            require_revision(request, row)
            for key, value in values.items():
                setattr(row, key, value)
            row.save(update_fields=[*values, "updated_at"])
        else:
            supplied = request.headers.get("If-Match")
            if supplied != '"new-preferences"':
                raise APIError(412 if supplied else 428, "Read current preferences before saving.")
            row = StudentPreferences.objects.create(student=student, **values)
    return resource(row, preference_data)


def citations_for(tenant, scheme_code, search, locale):
    queries = {word.casefold() for word in re.findall(r"\S+", search)[:12] if len(word) > 1}
    if not queries:
        return []
    circulars = PolicyCircular.objects.filter(
        institution=tenant, status=PolicyCircular.Status.PUBLISHED, scheme__is_active=True,
    ).select_related("scheme")
    if scheme_code:
        circulars = circulars.filter(scheme__code=scheme_code)
    circulars = list(circulars.order_by("-updated_at", "pk")[:100])
    translations = {
        row.circular_id: row.paragraphs
        for row in PolicyTranslation.objects.filter(circular__in=circulars, locale=locale, approved_at__isnull=False)
    }
    matches = []
    for circular in circulars:
        for index, clause in enumerate(circular.clauses):
            translated = translations.get(circular.pk)
            display = translated[index] if translated else clause["text"]
            words = f"{circular.title} {display} {clause['text']}".casefold()
            strength = sum(word in words for word in queries)
            if strength > 0:
                matches.append((strength, {
                    **citation(circular, clause), "text": display, "sourceText": clause["text"],
                    "textLocale": locale if translated else circular.source_locale, "sourceLocale": circular.source_locale,
                }))
    matches.sort(key=lambda result: result[0], reverse=True)
    return [match for _, match in matches[:5]]


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def guidance(request):
    body = json_object(request, allowed={"query", "scheme_code", "locale"})
    search = text_value(body, "query", 300, required=True)
    scheme = text_value(body, "scheme_code", 64)
    locale = text_value(body, "locale", 5)
    if locale and locale not in LOCALES:
        raise APIError(400, "Choose en, hi, or pa.")
    if not locale:
        locale = StudentPreferences.objects.filter(student=request.portal_user).values_list("locale", flat=True).first() or "en"
    findings = citations_for(institution(request), scheme, search, locale)
    return JsonResponse({
        "status": "CITED_EXCERPTS" if findings else "INSUFFICIENT_EVIDENCE",
        "citations": findings, "locale": locale,
        "supportPath": "/api/v1/support/cases/",
    })


NEXT_ACTIONS = {
    ApplicationStatus.DRAFT: "COMPLETE_DRAFT",
    ApplicationStatus.NEEDS_REUPLOAD: "REPLACE_DOCUMENT",
    ApplicationStatus.DOCUMENTS_PENDING: "UPLOAD_MISSING_DOCUMENT",
    ApplicationStatus.FINAL_AWARDED: "READ_AWARD",
    ApplicationStatus.FINAL_NOT_AWARDED: "READ_DECISION",
}


@require_GET
@require_roles(Role.STUDENT)
def tasks(request):
    rows = visible_applications(request.portal_user).exclude(status=ApplicationStatus.WITHDRAWN).order_by("scheme__deadline", "pk")
    return page(request, rows, lambda app: {
        "applicationId": str(app.pk), "schemeCode": app.scheme.code, "status": app.status,
        "nextAction": NEXT_ACTIONS.get(app.status, "TRACK_REVIEW"),
        "deadline": app.scheme.deadline.isoformat(),
    })


def case_rows(request):
    tenant = institution(request)
    rows = SupportCase.objects.filter(institution=tenant)
    if request.portal_user.role == Role.STUDENT:
        return rows.filter(student=request.portal_user)
    user = request.portal_user
    support, privacy = user.has_perm(SUPPORT_PERMISSION), user.has_perm(PRIVACY_PERMISSION)
    if support and privacy:
        return rows
    if support:
        return rows.exclude(kind__in=PRIVACY_TYPES)
    if privacy:
        return rows.filter(kind__in=PRIVACY_TYPES)
    raise APIError(403, "Support or privacy case permission is required.")


def case_data(row):
    return {
        "id": str(row.pk), "kind": row.kind, "message": row.message, "status": row.status, "resolution": row.resolution,
        "appointmentAt": row.appointment_at.isoformat() if row.appointment_at else None,
        "createdAt": row.created_at.isoformat(), "updatedAt": row.updated_at.isoformat(),
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT, Role.ADMIN)
def cases(request):
    if request.method == "GET":
        return page(request, case_rows(request), case_data)
    if request.portal_user.role != Role.STUDENT:
        raise APIError(403, "Only students can open their support requests.")
    body = json_object(request, allowed={"kind", "message"})
    kind = text_value(body, "kind", 24, required=True)
    message = text_value(body, "message", 2000, required=True)
    if kind not in SupportCase.Type.values:
        raise APIError(400, "Choose a supported case type.")
    with transaction.atomic():
        tenant = institution(request)
        User.objects.select_for_update().get(pk=request.portal_user.pk)
        pending = command(request, "new-support-case", body)
        if pending and pending.resource_id:
            row = get_object_or_404(case_rows(request), pk=pending.resource_id)
        else:
            if case_rows(request).filter(status__in=[SupportCase.Status.OPEN, SupportCase.Status.IN_PROGRESS]).count() >= 5:
                raise APIError(409, "There are already five active support cases.")
            row = SupportCase.objects.create(institution=tenant, student=request.portal_user, kind=kind, message=message)
            audit(request, "support.case_opened", row.pk, category=kind)
            complete_command(pending, row.pk)
    return resource(row, case_data, status=201, location=f"/api/v1/support/cases/{row.pk}/")


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_roles(Role.STUDENT, Role.ADMIN)
def case_detail(request, case_id):
    if request.method == "GET":
        return resource(get_object_or_404(case_rows(request), pk=case_id), case_data)
    if request.portal_user.role != Role.ADMIN:
        raise APIError(403, "Only authorised officers handle support cases.")
    body = json_object(request, allowed={"status", "resolution", "appointment_at"})
    state = text_value(body, "status", 16, required=True)
    resolution = text_value(body, "resolution", 1000, required=True)
    raw_appointment = text_value(body, "appointment_at", 40)
    appointment = None
    if raw_appointment:
        try:
            appointment = parse_datetime(raw_appointment)
        except ValueError:
            pass
        if appointment is None or timezone.is_naive(appointment) or appointment <= timezone.now():
            raise APIError(400, "Provide an appointment time in the future with a timezone offset.")
    with transaction.atomic():
        row = get_object_or_404(case_rows(request).select_for_update(), pk=case_id)
        require_revision(request, row)
        valid = {
            SupportCase.Status.OPEN: {SupportCase.Status.IN_PROGRESS, SupportCase.Status.DECLINED},
            SupportCase.Status.IN_PROGRESS: {SupportCase.Status.IN_PROGRESS, SupportCase.Status.RESOLVED, SupportCase.Status.DECLINED},
        }
        if state not in valid.get(row.status, set()):
            raise APIError(409, "That support case transition is unavailable.")
        if appointment and (row.kind != SupportCase.Type.APPOINTMENT or state != SupportCase.Status.IN_PROGRESS):
            raise APIError(400, "Schedule an appointment on an in-progress appointment case.")
        if state == SupportCase.Status.RESOLVED and row.kind == SupportCase.Type.ERASURE:
            raise APIError(409, "An erasure case requires the approved retention and purge workflow.")
        row.status, row.resolution = state, resolution
        if appointment:
            row.appointment_at = appointment
        row.save(update_fields=["status", "resolution", "appointment_at", "updated_at"])
        audit(request, "support.case_transition", row.pk, state=state, category=row.kind)
    return resource(row, case_data)


def hold_data(row):
    return {
        "id": str(row.pk), "studentId": str(row.student_id), "reason": row.reason,
        "createdAt": row.created_at.isoformat(), "releasedAt": row.released_at.isoformat() if row.released_at else None,
        "updatedAt": row.updated_at.isoformat(),
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def legal_holds(request):
    require_permission(request.portal_user, HOLD_PERMISSION)
    if request.method == "GET":
        return page(request, LegalHold.objects.filter(institution=institution(request)), hold_data)
    body = json_object(request, allowed={"student_id", "reason"})
    student_id = uuid_value(body.get("student_id"), "student_id")
    reason = text_value(body, "reason", 500, required=True)
    with transaction.atomic():
        tenant = institution(request, lock=True)
        student = get_object_or_404(User, tenant_id=tenant.pk, role=Role.STUDENT, pk=student_id)
        row, created = LegalHold.objects.get_or_create(
            institution=tenant, student=student, released_at__isnull=True,
            defaults={"created_by": request.portal_user, "reason": reason},
        )
        if not created and row.reason != reason:
            raise APIError(409, "An active hold already exists for this student.")
        if created:
            audit(request, "privacy.hold_created", row.pk)
    return resource(row, hold_data, status=201 if created else 200)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def release_hold(request, hold_id):
    require_permission(request.portal_user, HOLD_PERMISSION)
    body = json_object(request, allowed={"reason"})
    reason = text_value(body, "reason", 500, required=True)
    with transaction.atomic():
        tenant = institution(request, lock=True)
        row = get_object_or_404(LegalHold.objects.select_for_update(), institution=tenant, pk=hold_id)
        require_revision(request, row)
        if row.created_by_id == request.portal_user.pk:
            raise APIError(403, "An independent privacy officer must release a legal hold.")
        if not row.released_at:
            row.released_at, row.released_by = timezone.now(), request.portal_user
            row.save(update_fields=["released_at", "released_by", "updated_at"])
            audit(request, "privacy.hold_released", row.pk, reason=reason)
    return resource(row, hold_data)
