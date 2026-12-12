"""Unified profile, avatar, settings, password change, onboarding KYC upload, and AI assist endpoints."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.identity.authentication import require_roles
from apps.institutions.models import StudentPreferences
from apps.notifications.models import EmailOutbox
from apps.notifications.publisher import queue_email_notification
from certischolar.api import APIError, json_object, text_value
from services.ai_client import (
    DEFAULT_DRAFT_TEMPLATES, analyze_document_remote, draft_text_with_ai, local_onboarding_ocr_fallback, score_risk,
)

from .models import AuthAuditEvent, OnboardingVerification, Role, User, UserProfile

ALL_ROLES = (Role.STUDENT, Role.REVIEWER, Role.COMMITTEE, Role.ADMIN, Role.AGENCY)
MAX_AVATAR_BYTES = 2 * 1024 * 1024
MAX_ONBOARDING_BYTES = 5 * 1024 * 1024
VALID_LOCALES = {"en", "hi", "pa", "bn"}
VALID_DENSITIES = {"compact", "comfortable"}
VALID_ONBOARDING_DOC_TYPES = {
    "STUDENT_ID",
    "ADMISSION_LETTER",
    "MARKSHEET_12TH",
    "INCOME_CERTIFICATE",
    "CSR_TRUST_DEED",
    "AGENCY_MANDATE",
    "STAFF_ID",
    "APPOINTMENT_LETTER",
}


def _sniff_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _sniff_doc_mime(data: bytes) -> str | None:
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    return _sniff_image_mime(data)


def ensure_profile(user: User) -> UserProfile:
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile


def ensure_onboarding(user: User) -> OnboardingVerification:
    row, _ = OnboardingVerification.objects.get_or_create(user=user)
    return row


def profile_payload(user: User) -> dict:
    profile = ensure_profile(user)
    onboarding = ensure_onboarding(user)
    avatar_url = f"/api/v1/account/avatar/{user.pk}/" if profile.avatar_bytes else (user.picture_url or None)
    return {
        "id": str(user.pk),
        "email": user.email,
        "fullName": user.full_name,
        "regId": user.reg_id or "",
        "role": user.role,
        "tenantId": user.tenant_id,
        "emailVerified": user.email_verified,
        "phone": profile.phone,
        "city": profile.city,
        "state": profile.state,
        "bio": profile.bio,
        "department": profile.department,
        "educationLevel": profile.education_level,
        "categoryCode": profile.category_code,
        "gender": profile.gender,
        "defaultPercentage": float(profile.default_percentage) if profile.default_percentage is not None else None,
        "defaultAnnualIncome": profile.default_annual_income,
        "designation": profile.designation,
        "organisationName": profile.organisation_name,
        "avatarUrl": avatar_url,
        "profileCompleteness": profile.completeness(),
        "onboarding": onboarding.to_summary(include_ocr=True),
        "updatedAt": profile.updated_at.isoformat(),
    }


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_roles(*ALL_ROLES)
def account_profile(request):
    user = request.portal_user
    if request.method == "GET":
        return JsonResponse(profile_payload(user))

    allowed = {
        "fullName", "regId", "phone", "city", "state", "bio", "department",
        "educationLevel", "categoryCode", "gender",
        "defaultPercentage", "defaultAnnualIncome", "designation", "organisationName",
    }
    data = json_object(request, allowed=allowed)
    try:
        with transaction.atomic():
            profile = UserProfile.objects.select_for_update().filter(user=user).first() or ensure_profile(user)
            user_fields = []
            if "fullName" in data:
                full_name = text_value(data, "fullName", 160, required=True)
                if full_name != user.full_name:
                    user.full_name = full_name
                    user_fields.append("full_name")
            if "regId" in data and user.role == Role.STUDENT:
                reg_val = text_value(data, "regId", 32, required=False).upper() or None
                if reg_val != user.reg_id:
                    if reg_val and User.objects.filter(reg_id=reg_val).exclude(pk=user.pk).exists():
                        raise APIError(409, "That registration number is already linked to another account.")
                    user.reg_id = reg_val
                    user_fields.append("reg_id")

        text_map = {
            "phone": ("phone", 32),
            "city": ("city", 80),
            "state": ("state", 80),
            "bio": ("bio", 1500),
            "department": ("department", 120),
            "educationLevel": ("education_level", 80),
            "categoryCode": ("category_code", 32),
            "gender": ("gender", 32),
            "designation": ("designation", 120),
            "organisationName": ("organisation_name", 160),
        }
        profile_fields = []
        for api_key, (model_key, max_len) in text_map.items():
            if api_key in data:
                val = text_value(data, api_key, max_len, required=False)
                if getattr(profile, model_key) != val:
                    setattr(profile, model_key, val)
                    profile_fields.append(model_key)

        if "defaultPercentage" in data:
            raw_pct = data["defaultPercentage"]
            if raw_pct in (None, ""):
                profile.default_percentage = None
            else:
                try:
                    pct = Decimal(str(raw_pct))
                except (InvalidOperation, ValueError):
                    raise APIError(400, "defaultPercentage must be a valid decimal.") from None
                if not Decimal("0") <= pct <= Decimal("100"):
                    raise APIError(400, "defaultPercentage must be between 0 and 100.")
                profile.default_percentage = pct
            profile_fields.append("default_percentage")

        if "defaultAnnualIncome" in data:
            raw_inc = data["defaultAnnualIncome"]
            if raw_inc in (None, ""):
                profile.default_annual_income = None
            else:
                try:
                    inc = int(raw_inc)
                except (TypeError, ValueError):
                    raise APIError(400, "defaultAnnualIncome must be a non-negative integer.") from None
                if inc < 0 or inc > 2_000_000_000:
                    raise APIError(400, "defaultAnnualIncome is out of range.")
                profile.default_annual_income = inc
            profile_fields.append("default_annual_income")

        if user_fields:
            user.save(update_fields=[*user_fields, "updated_at"])
        if profile_fields:
            profile.save(update_fields=[*profile_fields, "updated_at"])
    except IntegrityError:
        raise APIError(409, "That registration number is already linked to another account.") from None

    return JsonResponse(profile_payload(user))


@csrf_exempt
@require_http_methods(["POST", "DELETE"])
@require_roles(*ALL_ROLES)
def account_avatar(request):
    user = request.portal_user
    profile = ensure_profile(user)
    if request.method == "DELETE":
        profile.avatar_bytes = None
        profile.avatar_mime = ""
        profile.save(update_fields=["avatar_bytes", "avatar_mime", "updated_at"])
        return JsonResponse({"avatarUrl": None})

    uploaded = request.FILES.get("file")
    if uploaded is None:
        raise APIError(400, "Upload an image file under the 'file' form field.")
    if uploaded.size <= 0 or uploaded.size > MAX_AVATAR_BYTES:
        raise APIError(400, "Avatar image must be at most 2 MiB.")
    raw = uploaded.read(MAX_AVATAR_BYTES + 1)
    if len(raw) > MAX_AVATAR_BYTES:
        raise APIError(400, "Avatar image exceeds 2 MiB.")
    mime = _sniff_image_mime(raw)
    if not mime:
        raise APIError(400, "Avatar must be PNG, JPEG, or WebP.")
    profile.avatar_bytes = raw
    profile.avatar_mime = mime
    profile.save(update_fields=["avatar_bytes", "avatar_mime", "updated_at"])
    return JsonResponse({"avatarUrl": f"/api/v1/account/avatar/{user.pk}/?v={int(profile.updated_at.timestamp())}"})


@require_GET
@require_roles(*ALL_ROLES)
def account_avatar_image(request, user_id):
    actor = request.portal_user
    if str(actor.pk) != str(user_id) and actor.role != Role.ADMIN:
        raise APIError(403, "Access denied.")
    profile = get_object_or_404(UserProfile, user_id=user_id, user__tenant_id=actor.tenant_id)
    if not profile.avatar_bytes:
        raise APIError(404, "Avatar not uploaded.")
    resp = HttpResponse(bytes(profile.avatar_bytes), content_type=profile.avatar_mime or "image/png")
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_roles(*ALL_ROLES)
def account_settings(request):
    user = request.portal_user
    profile = ensure_profile(user)
    if request.method == "GET":
        return JsonResponse(profile.merged_settings())

    allowed = {
        "emailNotifications", "inAppNotifications", "deadlineReminders",
        "locale", "fontScale", "density", "reducedMotion", "personalization",
    }
    data = json_object(request, allowed=allowed)
    merged = profile.merged_settings()
    for bkey in ("emailNotifications", "inAppNotifications", "deadlineReminders", "reducedMotion", "personalization"):
        if bkey in data:
            if type(data[bkey]) is not bool:
                raise APIError(400, f"{bkey} must be a boolean.")
            merged[bkey] = data[bkey]
    if "locale" in data:
        loc = text_value(data, "locale", 5, required=True).lower()
        if loc not in VALID_LOCALES:
            raise APIError(400, "Choose a supported language (en, hi, pa, bn).")
        merged["locale"] = loc
    if "density" in data:
        dens = text_value(data, "density", 20, required=True).lower()
        if dens not in VALID_DENSITIES:
            raise APIError(400, "density must be compact or comfortable.")
        merged["density"] = dens
    if "fontScale" in data:
        scale = data["fontScale"]
        if type(scale) is not int or not 85 <= scale <= 130:
            raise APIError(400, "fontScale must be an integer between 85 and 130.")
        merged["fontScale"] = scale

    profile.settings_json = merged
    profile.save(update_fields=["settings_json", "updated_at"])
    if user.role == Role.STUDENT:
        StudentPreferences.objects.update_or_create(
            student=user,
            defaults={
                "locale": merged["locale"],
                "font_scale": merged["fontScale"],
                "reduced_motion": merged["reducedMotion"],
                "reminders": merged["deadlineReminders"],
                "personalization": merged["personalization"],
            },
        )
    return JsonResponse(merged)


@csrf_exempt
@require_POST
@require_roles(*ALL_ROLES)
def account_change_password(request):
    user = request.portal_user
    data = json_object(request, allowed={"currentPassword", "newPassword"})
    current_pw = data.get("currentPassword") or ""
    new_pw = data.get("newPassword") or ""
    if not isinstance(current_pw, str) or not isinstance(new_pw, str):
        raise APIError(400, "Passwords must be text strings.")
    if not user.has_usable_password() or not user.check_password(current_pw):
        raise APIError(400, "Current password is incorrect.")
    try:
        validate_password(new_pw, user=user)
    except DjangoValidationError as exc:
        raise APIError(400, " ".join(exc.messages)) from None

    with transaction.atomic():
        user.set_password(new_pw)
        user.session_revoked_before = timezone.now()
        user.password_failed_attempts = 0
        user.password_locked_until = None
        user.save(update_fields=["password", "session_revoked_before", "password_failed_attempts", "password_locked_until", "updated_at"])
        AuthAuditEvent.objects.create(
            event_type="PASSWORD_CHANGED",
            outcome="success",
            user=user,
            role=user.role,
            provider=user.auth_provider,
            detail="Account password rotated from Settings page.",
        )
    return JsonResponse({"updated": True})


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(*ALL_ROLES)
def account_onboarding(request):
    user = request.portal_user
    onboarding = ensure_onboarding(user)
    if request.method == "GET":
        return JsonResponse(onboarding.to_summary(include_ocr=True))

    if not onboarding.can_upload:
        if onboarding.is_verified:
            raise APIError(403, "Your account is already verified and document uploads are locked.", code="onboarding_locked")
        if onboarding.status in {OnboardingVerification.Status.SUBMITTED, OnboardingVerification.Status.UNDER_REVIEW}:
            raise APIError(
                403,
                "Your verification document is already submitted and under Admin review. You can re-upload only after an Admin grants re-upload access.",
                code="reupload_access_required",
            )
        raise APIError(
            403,
            "Re-upload access has not been granted by an administrator.",
            code="reupload_access_required",
        )

    uploaded = request.FILES.get("file")
    if uploaded is None:
        raise APIError(400, "Attach an identity or authority document under 'file'.")
    if uploaded.size <= 0 or uploaded.size > MAX_ONBOARDING_BYTES:
        raise APIError(400, "Onboarding document must be at most 5 MiB.")
    raw = uploaded.read(MAX_ONBOARDING_BYTES + 1)
    if len(raw) > MAX_ONBOARDING_BYTES:
        raise APIError(400, "Onboarding document exceeds 5 MiB.")
    mime = _sniff_doc_mime(raw)
    if not mime:
        raise APIError(400, "Document must be PDF, PNG, JPEG, or WebP.")

    doc_type = str(request.POST.get("document_type") or "STUDENT_ID").strip().upper()
    if doc_type not in VALID_ONBOARDING_DOC_TYPES:
        raise APIError(400, "Select a valid onboarding document type.")

    try:
        declared = json.loads(request.POST.get("declared_data") or "{}")
    except json.JSONDecodeError:
        raise APIError(400, "declared_data must be valid JSON.") from None
    if not isinstance(declared, dict):
        raise APIError(400, "declared_data must be a JSON object.")

    profile = ensure_profile(user)
    declared_ctx = {
        "fullName": declared.get("fullName") or user.full_name,
        "regId": declared.get("regId") or user.reg_id or "",
        "department": declared.get("department") or profile.department,
        "percentage": declared.get("percentage") or (float(profile.default_percentage) if profile.default_percentage is not None else None),
        "annualIncome": declared.get("annualIncome") or profile.default_annual_income,
        "organisationName": declared.get("organisationName") or profile.organisation_name,
        "registrationId": declared.get("registrationId") or "",
    }
    sha = hashlib.sha256(raw).hexdigest()
    duplicate = OnboardingVerification.objects.filter(sha256_checksum=sha).exclude(user=user).exists()

    ocr_data = analyze_document_remote(
        raw, mime_type=mime, doc_type=doc_type, tenant=user.tenant_id, declared_profile=declared_ctx
    ) or local_onboarding_ocr_fallback(raw, mime, doc_type=doc_type, declared_profile=declared_ctx)

    ai_ver = ocr_data.get("aiVerification") or {}
    image_ver = ocr_data.get("imageVerification") or {}
    image_suspicious = image_ver.get("status") == "SUSPICIOUS"
    extracted = ai_ver.get("extractedFields") or {}
    consistency = ai_ver.get("consistencyStatus") or "NEEDS_REVIEW"
    profile_delta = 0.55 if consistency == "MISMATCH_DETECTED" else (0.2 if consistency == "NEEDS_REVIEW" and not extracted else 0.0)
    age_hours = max(0.5, (timezone.now() - user.created_at).total_seconds() / 3600.0)
    recent_sub = 1 if (onboarding.submitted_at and onboarding.submitted_at >= timezone.now() - timedelta(hours=24)) else 0
    risk = score_risk({
        "claimed_percentage": declared_ctx.get("percentage"),
        "ocr_percentage": extracted.get("percentage"),
        "claimed_income": declared_ctx.get("annualIncome"),
        "ocr_income": extracted.get("annualIncome"),
        "duplicate_checksum": duplicate,
        "submission_velocity_24h": recent_sub,
        "ocr_confidence": ocr_data.get("aggregateConfidence", 0.75),
        "has_digital_signature": (ocr_data.get("credential") or {}).get("status") == "SIGNATURE_VALID",
        "doc_type_mismatch": consistency == "MISMATCH_DETECTED" or image_suspicious,
        "onboarding_profile_delta": profile_delta,
        "account_age_hours": age_hours,
        "prior_rejections": 1 if onboarding.rejection_reason else 0,
        "statement_text": (ocr_data.get("rawText") or "")[:1200],
    })

    now = timezone.now()
    with transaction.atomic():
        onboarding = OnboardingVerification.objects.select_for_update().get(user=user)
        onboarding.status = OnboardingVerification.Status.UNDER_REVIEW
        onboarding.kyc_status = OnboardingVerification.KycStatus.IN_REVIEW
        onboarding.document_type = doc_type
        onboarding.file_name = (uploaded.name or "onboarding-document")[:255]
        onboarding.mime_type = mime
        onboarding.file_bytes = raw
        onboarding.sha256_checksum = sha
        onboarding.declared_data = declared_ctx
        onboarding.ocr_summary = ocr_data
        onboarding.risk_score = risk["riskScore"]
        onboarding.risk_level = risk["riskLevel"]
        onboarding.risk_factors = risk["riskFactors"]
        onboarding.rejection_reason = ""
        onboarding.submitted_at = now
        onboarding.save()

        # Sync declared convenience attributes back onto profile and unverified student reg_id
        candidate_reg = str(declared_ctx.get("regId") or extracted.get("registrationId") or "").strip().upper()
        if (
            user.role == Role.STUDENT
            and candidate_reg
            and not user.reg_id
            and len(candidate_reg) <= 32
            and not User.objects.filter(reg_id=candidate_reg).exclude(pk=user.pk).exists()
        ):
            user.reg_id = candidate_reg
            user.save(update_fields=["reg_id", "updated_at"])
        p_updates = []
        if declared_ctx.get("department") and not profile.department:
            profile.department = str(declared_ctx["department"])[:120]
            p_updates.append("department")
        if declared_ctx.get("organisationName") and not profile.organisation_name:
            profile.organisation_name = str(declared_ctx["organisationName"])[:160]
            p_updates.append("organisation_name")
        if p_updates:
            profile.save(update_fields=[*p_updates, "updated_at"])

        for admin_user in User.objects.filter(tenant_id=user.tenant_id, role=Role.ADMIN, is_active=True)[:5]:
            queue_email_notification(
                to_email=admin_user.email,
                template_name="onboarding_submitted",
                recipient_name=admin_user.full_name,
                scheme_title=f"{user.full_name} ({user.role})",
                tenant_id=user.tenant_id,
                priority=EmailOutbox.PRIORITY_NORMAL,
            )

    return JsonResponse(onboarding.to_summary(include_ocr=True), status=201)


@require_GET
@require_roles(*ALL_ROLES)
def account_onboarding_document(request, user_id):
    actor = request.portal_user
    if str(actor.pk) != str(user_id) and actor.role != Role.ADMIN:
        raise APIError(403, "Only the account owner or an institutional Admin can preview this onboarding file.")
    row = get_object_or_404(OnboardingVerification, user_id=user_id, user__tenant_id=actor.tenant_id)
    if not row.file_bytes:
        raise APIError(404, "No onboarding document uploaded yet.")
    resp = HttpResponse(bytes(row.file_bytes), content_type=row.mime_type or "application/pdf")
    safe_name = (row.file_name or "onboarding").replace('"', "").replace("\r", "").replace("\n", "")
    resp["Content-Disposition"] = f'inline; filename="{safe_name}"'
    resp["X-Document-Mime"] = row.mime_type or "application/pdf"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@csrf_exempt
@require_POST
@require_roles(*ALL_ROLES)
def ai_assist(request):
    data = json_object(request, allowed={"task", "context"})
    task = text_value(data, "task", 64, required=True)
    if task not in DEFAULT_DRAFT_TEMPLATES:
        raise APIError(400, f"Unsupported AI assist task '{task}'.")
    context = data.get("context") or {}
    if not isinstance(context, dict):
        raise APIError(400, "context must be a JSON object.")
    return JsonResponse(draft_text_with_ai(task, context))
