"""Student-owned award claims, disclosure preview, consent, and receipts."""

import json
import secrets
from datetime import timedelta

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.committees.models import AwardOffer, ScholarPassport
from apps.documents.models import ApplicationStatus
from apps.documents.workflow import command, complete_command, event
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from certischolar.api import APIError, json_object, page, text_value, uuid_value

from .events import notify_partner
from .models import DisclosureReceipt, PartnerClient, PartnerKey, PartnerReferral, PassportConsent
from .partners import digest, fields_value, partner_auth, sandbox_tenant

PURPOSE = "SCHOLARSHIP_REFERRAL"


def passports(request):
    return ScholarPassport.objects.filter(
        application__applicant=request.portal_user, application__status=ApplicationStatus.FINAL_AWARDED,
        application__applicant__tenant_id=request.portal_user.tenant_id,
    ).exclude(offer__response=AwardOffer.Response.DECLINED).select_related("application__scheme").order_by("-issued_at", "pk")


def award_claims(passport):
    return {
        "schemeCode": passport.application.scheme.code, "academicCycle": passport.academic_cycle,
        "awardBenefit": passport.awarded_benefit, "issuedAt": passport.issued_at.isoformat(),
    }


def passport_data(passport):
    return {"id": str(passport.pk), "applicationId": str(passport.application_id), "claims": award_claims(passport)}


@require_GET
@require_roles(Role.STUDENT)
def student_passports(request):
    return page(request, passports(request), passport_data)


@require_GET
@require_roles(Role.STUDENT)
def student_passport(request, passport_id):
    return JsonResponse(passport_data(get_object_or_404(passports(request), pk=passport_id)))


def payload_digest(passport, partner_id, purpose, fields):
    claims = award_claims(passport)
    presentation = {
        "recipientId": str(partner_id), "purpose": purpose,
        "claims": {name: claims[name] for name in fields},
    }
    return presentation, digest(json.dumps(presentation, sort_keys=True, separators=(",", ":")))


def preview(request, passport_id, data, *, lock=False):
    tenant = sandbox_tenant(request)
    passport = get_object_or_404(passports(request), pk=passport_id)
    partner_id = uuid_value(data.get("partner_id"), "partner_id")
    rows = PartnerClient.objects.filter(institution=tenant, status=PartnerClient.Status.APPROVED)
    partner = get_object_or_404(rows.select_for_update() if lock else rows, pk=partner_id)
    fields = fields_value(data)
    purpose = text_value(data, "purpose", 32, required=True)
    if purpose != PURPOSE or not set(fields) <= set(partner.fields):
        raise APIError(400, "The purpose or requested fields are outside the partner's approved scope.")
    return passport, partner, fields, purpose


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def disclosure_preview(request, passport_id):
    data = json_object(request, allowed={"partner_id", "fields", "purpose"})
    passport, partner, fields, purpose = preview(request, passport_id, data)
    payload, fingerprint = payload_digest(passport, partner.pk, purpose, fields)
    return JsonResponse({
        **payload, "mode": "SANDBOX", "recipientName": partner.name, "previewDigest": fingerprint, "fields": fields,
    })


def consent_data(row):
    return {
        "id": str(row.pk), "partnerId": str(row.partner_id), "purpose": row.purpose, "fields": row.fields,
        "status": "REVOKED" if row.revoked_at else "EXPIRED" if row.expires_at <= timezone.now() else "ACTIVE",
        "expiresAt": row.expires_at.isoformat(),
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT)
def passport_consents(request, passport_id):
    sandbox_tenant(request)
    if request.method == "GET":
        passport = get_object_or_404(passports(request), pk=passport_id)
        return page(request, passport.disclosure_consents.all(), consent_data)
    data = json_object(request, allowed={"partner_id", "fields", "purpose", "preview_digest", "confirmed", "valid_hours"})
    supplied = text_value(data, "preview_digest", 64, required=True)
    hours = data.get("valid_hours", 24)
    if data.get("confirmed") is not True or type(hours) is not int or not 1 <= hours <= 168:
        raise APIError(400, "Confirm the disclosure and choose validity between 1 and 168 hours.")
    with transaction.atomic():
        passport, partner, fields, purpose = preview(request, passport_id, data, lock=True)
        record = command(request, "passport-consent", {"passport": str(passport_id), **data})
        if record and record.resource_id:
            return JsonResponse(consent_data(get_object_or_404(passport.disclosure_consents, pk=record.resource_id)), status=201)
        _, fingerprint = payload_digest(passport, partner.pk, purpose, fields)
        if not secrets.compare_digest(supplied.encode(), fingerprint.encode()):
            raise APIError(409, "The disclosure preview changed. Review the current preview.")
        row = passport.disclosure_consents.create(
            partner=partner, fields=fields, purpose=purpose, snapshot_digest=fingerprint,
            expires_at=timezone.now() + timedelta(hours=hours),
        )
        event(request, passport.application, "passport.consent_granted", consent_id=str(row.pk), partner_id=str(partner.pk))
        complete_command(record, row.pk)
    return JsonResponse(consent_data(row), status=201)


@csrf_exempt
@require_http_methods(["DELETE"])
@require_roles(Role.STUDENT)
def revoke_consent(request, passport_id, consent_id):
    sandbox_tenant(request)
    passport = get_object_or_404(passports(request), pk=passport_id)
    with transaction.atomic():
        row = get_object_or_404(passport.disclosure_consents.select_for_update(), pk=consent_id)
        if not row.revoked_at:
            now = timezone.now()
            row.revoked_at = now
            row.save(update_fields=["revoked_at"])
            PartnerReferral.objects.filter(consent=row, status=PartnerReferral.Status.PENDING).update(
                status=PartnerReferral.Status.CANCELLED, updated_at=now,
            )
            delivered = PartnerReferral.objects.filter(consent=row).exclude(
                status=PartnerReferral.Status.CANCELLED,
            ).first()
            if delivered:
                notify_partner(delivered, "consent.revoked")
            event(request, passport.application, "passport.consent_revoked", consent_id=str(row.pk))
    return JsonResponse(consent_data(row))


def referral_data(row):
    return {
        "id": str(row.pk), "consentId": str(row.consent_id), "status": row.status,
        "createdAt": row.created_at.isoformat(), "updatedAt": row.updated_at.isoformat(), "mode": "SANDBOX",
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT)
def passport_referrals(request, passport_id):
    sandbox_tenant(request)
    passport = get_object_or_404(passports(request), pk=passport_id)
    if request.method == "GET":
        return page(request, PartnerReferral.objects.filter(consent__passport=passport), referral_data)
    data = json_object(request, allowed={"consent_id"})
    consent_id = uuid_value(data.get("consent_id"), "consent_id")
    with transaction.atomic():
        consent = get_object_or_404(passport.disclosure_consents.select_for_update(of=("self",)), pk=consent_id)
        assert_consent(consent)
        referral, created = PartnerReferral.objects.get_or_create(consent=consent)
        if created:
            event(request, passport.application, "passport.referral_created", referral_id=str(referral.pk))
    return JsonResponse(referral_data(referral), status=201 if created else 200)


def assert_consent(consent):
    if (
        consent.revoked_at or consent.expires_at <= timezone.now()
        or consent.partner.status != PartnerClient.Status.APPROVED
        or consent.passport.application.status != ApplicationStatus.FINAL_AWARDED
        or not consent.passport.application.applicant.is_active
        or consent.partner.institution_id != consent.passport.application.applicant.tenant_id
        or not set(consent.fields) <= set(consent.partner.fields)
        or AwardOffer.objects.filter(passport=consent.passport, response=AwardOffer.Response.DECLINED).exists()
    ):
        raise APIError(409, "An active, recipient-bound consent grant is required.")


def receipt_data(record):
    return {
        "id": str(record.pk), "referralId": str(record.referral_id), "fields": record.fields,
        "payloadDigest": record.payload_digest, "deliveredAt": record.delivered_at.isoformat(), "mode": "SANDBOX",
    }


@require_GET
@require_roles(Role.STUDENT)
def passport_receipts(request, passport_id):
    sandbox_tenant(request)
    passport = get_object_or_404(passports(request), pk=passport_id)
    return page(request, DisclosureReceipt.objects.filter(referral__consent__passport=passport).order_by("-delivered_at", "pk"),
                receipt_data)


@require_GET
@partner_auth
def sandbox_referrals(request):
    now = timezone.now()
    rows = PartnerReferral.objects.filter(
        consent__partner_id=request.partner_key.partner_id,
        status=PartnerReferral.Status.PENDING, consent__expires_at__gt=now, consent__revoked_at__isnull=True,
        consent__passport__application__applicant__is_active=True,
        consent__passport__application__status=ApplicationStatus.FINAL_AWARDED,
    )
    return page(request, rows, referral_data)


def locked_exchange(request, referral_id):
    key = request.partner_key
    partner = PartnerClient.objects.select_for_update().get(pk=key.partner_id)
    if not PartnerKey.objects.filter(pk=key.pk, revoked_at__isnull=True, expires_at__gt=timezone.now()).exists():
        raise APIError(401, "The partner key is no longer valid.")
    if partner.status != PartnerClient.Status.APPROVED:
        raise APIError(403, "The partner agreement is no longer active.")
    referral_rows = PartnerReferral.objects.filter(consent__partner=partner)
    consent_id = get_object_or_404(referral_rows.only("consent_id"), pk=referral_id).consent_id
    consent = PassportConsent.objects.select_for_update(of=("self",)).select_related(
        "partner", "passport__application__scheme", "passport__application__applicant",
    ).get(pk=consent_id)
    return referral_rows.select_for_update(of=("self",)).get(pk=referral_id), consent


@csrf_exempt
@require_POST
@partner_auth
def sandbox_disclose(request, referral_id):
    json_object(request, allowed=set(), empty=True)
    with transaction.atomic():
        referral, consent = locked_exchange(request, referral_id)
        assert_consent(consent)
        payload, fingerprint = payload_digest(consent.passport, consent.partner_id, consent.purpose, consent.fields)
        if not secrets.compare_digest(fingerprint, consent.snapshot_digest):
            raise APIError(409, "The approved claim snapshot changed.")
        if referral.status not in {PartnerReferral.Status.PENDING, PartnerReferral.Status.DELIVERED}:
            raise APIError(409, "This referral is closed to further disclosures.")
        if referral.status == PartnerReferral.Status.DELIVERED:
            # Retries expose the existing receipt, with a fresh authorization check, only to the same credential.
            receipt = referral.receipt
            if receipt.partner_key_id != request.partner_key.pk:
                raise APIError(409, "This disclosure has already been delivered.")
        else:
            receipt = DisclosureReceipt.objects.create(
                referral=referral, partner_key=request.partner_key, payload_digest=fingerprint,
                fields=consent.fields, request_id=request.request_id,
            )
            referral.status = PartnerReferral.Status.DELIVERED
            referral.save(update_fields=["status", "updated_at"])
            notify_partner(referral, "referral.delivered")
    return JsonResponse({"mode": "SANDBOX", "disclosure": payload, "receipt": receipt_data(receipt)})


@csrf_exempt
@require_POST
@partner_auth
def sandbox_status(request, referral_id):
    data = json_object(request, allowed={"status"})
    state = text_value(data, "status", 16, required=True)
    if state not in {PartnerReferral.Status.ACKNOWLEDGED, PartnerReferral.Status.CLOSED}:
        raise APIError(400, "Choose ACKNOWLEDGED or CLOSED.")
    with transaction.atomic():
        row, _ = locked_exchange(request, referral_id)
        if row.status != state:
            valid = {
                PartnerReferral.Status.DELIVERED: PartnerReferral.Status.ACKNOWLEDGED,
                PartnerReferral.Status.ACKNOWLEDGED: PartnerReferral.Status.CLOSED,
            }
            if valid.get(row.status) != state:
                raise APIError(409, "The referral status cannot make that transition.")
            row.status = state
            row.save(update_fields=["status", "updated_at"])
            notify_partner(row, f"referral.{state.lower()}")
    return JsonResponse(referral_data(row))
