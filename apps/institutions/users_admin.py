"""Full-control institutional user directory, provisioning, profile editing, verification, and password control."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from apps.identity.account_views import ensure_onboarding
from apps.identity.authentication import require_roles
from apps.identity.models import OnboardingVerification, Role, User, UserProfile
from apps.marketplace.models import PublisherAgency
from certischolar.api import APIError, json_object, page, text_value

from .operations import audit, institution, require_permission, require_revision, resource

STAFF_PERMISSION = "institutions.manage_staff"

USER_CREATE_ALLOWED = {
    "email", "full_name", "reg_id", "role", "password", "active", "email_verified",
    "verification_status", "phone", "city", "state", "department", "designation",
    "organisation_name", "education_level", "category_code", "default_percentage",
    "default_annual_income", "bio", "reason",
}

USER_UPDATE_ALLOWED = {
    "email", "full_name", "reg_id", "role", "active", "email_verified",
    "verification_status", "phone", "city", "state", "department", "designation",
    "organisation_name", "education_level", "category_code", "default_percentage",
    "default_annual_income", "bio", "reason",
}


def _optional_decimal(value, field, *, minimum=0, maximum=100):
    if value in (None, ""):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise APIError(400, f"{field} must be a valid decimal.") from None
    if dec < Decimal(minimum) or dec > Decimal(maximum):
        raise APIError(400, f"{field} must be between {minimum} and {maximum}.")
    return dec.quantize(Decimal("0.01"))


def _optional_int(value, field, *, minimum=0, maximum=2_147_483_647):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise APIError(400, f"{field} must be an integer.")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        raise APIError(400, f"{field} must be an integer.") from None
    if parsed < minimum or parsed > maximum:
        raise APIError(400, f"{field} must be between {minimum} and {maximum}.")
    return parsed


def _apply_verification_status(onboarding: OnboardingVerification, status_value: str, actor: User, tenant, target: User, reason: str):
    normalized = (status_value or "").strip().lower()
    if normalized not in OnboardingVerification.Status.values:
        raise APIError(400, f"Invalid verification_status. Choose one of {', '.join(OnboardingVerification.Status.values)}.")
    now = timezone.now()
    onboarding.status = normalized
    if normalized == OnboardingVerification.Status.VERIFIED:
        onboarding.kyc_status = OnboardingVerification.KycStatus.APPROVED
        onboarding.rejection_reason = ""
        onboarding.reviewed_by = actor
        onboarding.reviewed_at = now
        if target.role == Role.AGENCY:
            PublisherAgency.objects.filter(institution=tenant, owner=target).update(
                status=PublisherAgency.Status.VERIFIED,
                verified_at=now,
                expires_on=(now + timedelta(days=365)).date(),
            )
    elif normalized == OnboardingVerification.Status.REJECTED:
        onboarding.kyc_status = OnboardingVerification.KycStatus.REJECTED
        onboarding.rejection_reason = reason or onboarding.rejection_reason or "Rejected by administrator."
        onboarding.reviewed_by = actor
        onboarding.reviewed_at = now
    elif normalized in (OnboardingVerification.Status.SUBMITTED, OnboardingVerification.Status.UNDER_REVIEW):
        onboarding.kyc_status = OnboardingVerification.KycStatus.IN_REVIEW
        onboarding.reviewed_by = actor
        onboarding.reviewed_at = now
    else:
        onboarding.kyc_status = OnboardingVerification.KycStatus.UNVERIFIED
        onboarding.rejection_reason = ""


def user_data(user: User) -> dict:
    profile = UserProfile.objects.filter(user=user).first()
    onboarding = OnboardingVerification.objects.filter(user=user).first()
    return {
        "id": str(user.pk),
        "email": user.email,
        "fullName": user.full_name,
        "regId": user.reg_id or "",
        "role": user.role,
        "tenantId": user.tenant_id,
        "active": bool(user.is_active),
        "emailVerified": bool(user.email_verified),
        "isStaff": bool(user.is_staff),
        "onboardingStatus": onboarding.status if onboarding else OnboardingVerification.Status.PENDING,
        "kycStatus": onboarding.kyc_status if onboarding else OnboardingVerification.KycStatus.UNVERIFIED,
        "isVerified": onboarding.is_verified if onboarding else False,
        "phone": profile.phone if profile else "",
        "city": profile.city if profile else "",
        "state": profile.state if profile else "",
        "department": profile.department if profile else "",
        "designation": profile.designation if profile else "",
        "organisationName": profile.organisation_name if profile else "",
        "educationLevel": profile.education_level if profile else "",
        "categoryCode": profile.category_code if profile else "",
        "defaultPercentage": str(profile.default_percentage) if profile and profile.default_percentage is not None else None,
        "defaultAnnualIncome": profile.default_annual_income if profile else None,
        "bio": profile.bio if profile else "",
        "profileCompleteness": profile.completeness() if profile else 0,
        "createdAt": user.created_at.isoformat() if user.created_at else None,
        "updatedAt": user.updated_at.isoformat() if user.updated_at else None,
    }


def _tenant_users(tenant):
    return User.objects.filter(tenant_id=tenant.pk).order_by("-created_at", "email", "pk")


def _summary_counts(base_qs) -> dict:
    return {
        "totalUsers": base_qs.count(),
        "totalStudents": base_qs.filter(role=Role.STUDENT).count(),
        "totalReviewers": base_qs.filter(role=Role.REVIEWER).count(),
        "totalCommittee": base_qs.filter(role=Role.COMMITTEE).count(),
        "totalAgencies": base_qs.filter(role=Role.AGENCY).count(),
        "totalAdmins": base_qs.filter(role=Role.ADMIN).count(),
        "activeUsers": base_qs.filter(is_active=True).count(),
        "suspendedUsers": base_qs.filter(is_active=False).count(),
    }


def _apply_profile_fields(profile: UserProfile, payload: dict) -> bool:
    changed = False
    text_fields = {
        "phone": 24,
        "city": 80,
        "state": 80,
        "department": 120,
        "designation": 120,
        "organisation_name": 160,
        "education_level": 64,
        "category_code": 32,
        "bio": 1000,
    }
    for field, limit in text_fields.items():
        if field in payload:
            setattr(profile, field, text_value(payload, field, limit, required=False))
            changed = True
    if "default_percentage" in payload:
        profile.default_percentage = _optional_decimal(payload.get("default_percentage"), "default_percentage")
        changed = True
    if "default_annual_income" in payload:
        profile.default_annual_income = _optional_int(payload.get("default_annual_income"), "default_annual_income")
        changed = True
    return changed


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def users_collection(request):
    actor = request.portal_user
    require_permission(actor, STAFF_PERMISSION)
    tenant = institution(request)

    if request.method == "GET":
        base_qs = _tenant_users(tenant)
        summary = _summary_counts(base_qs)
        rows = base_qs

        role = text_value(request.GET, "role", 24).lower()
        if role:
            if role not in Role.values:
                raise APIError(400, "Invalid role filter.")
            rows = rows.filter(role=role)

        status_filter = text_value(request.GET, "status", 24).lower()
        if status_filter == "active":
            rows = rows.filter(is_active=True)
        elif status_filter == "suspended":
            rows = rows.filter(is_active=False)
        elif status_filter == OnboardingVerification.Status.PENDING:
            rows = rows.filter(Q(onboarding__status=status_filter) | Q(onboarding__isnull=True))
        elif status_filter in OnboardingVerification.Status.values:
            rows = rows.filter(onboarding__status=status_filter)
        elif status_filter:
            raise APIError(400, "Invalid status filter.")

        search = text_value(request.GET, "search", 120)
        if search:
            rows = rows.filter(
                Q(email__icontains=search)
                | Q(full_name__icontains=search)
                | Q(reg_id__icontains=search)
                | Q(profile__department__icontains=search)
                | Q(profile__organisation_name__icontains=search)
            ).distinct()

        response = page(request, rows, user_data)
        import json
        body = json.loads(response.content)
        body["summary"] = summary
        return JsonResponse(body, status=200)

    payload = json_object(request, allowed=USER_CREATE_ALLOWED)
    email = text_value(payload, "email", 254, required=True).lower()
    try:
        validate_email(email)
    except ValidationError:
        raise APIError(400, "Enter a valid email address.") from None
    full_name = text_value(payload, "full_name", 160, required=True)
    reg_id = text_value(payload, "reg_id", 32, required=False).upper() or None
    role = text_value(payload, "role", 24, required=True).lower()
    if role not in Role.values:
        raise APIError(400, f"role must be one of {', '.join(Role.values)}.")
    password = payload.get("password")
    if password is not None:
        if not isinstance(password, str) or len(password) > 256:
            raise APIError(400, "password must be text up to 256 characters.")
        if password:
            try:
                validate_password(password)
            except ValidationError as exc:
                raise APIError(400, " ".join(exc.messages)) from None
    active = payload.get("active", True)
    email_verified = payload.get("email_verified", True)
    if type(active) is not bool or type(email_verified) is not bool:
        raise APIError(400, "active and email_verified must be booleans.")
    reason = text_value(payload, "reason", 500, required=False) or "Provisioned by institutional administrator."
    verification_status = text_value(payload, "verification_status", 24, required=False) or (
        OnboardingVerification.Status.VERIFIED if role != Role.STUDENT else OnboardingVerification.Status.PENDING
    )

    with transaction.atomic():
        if User.objects.filter(email=email).exists():
            raise APIError(409, "An account with this email already exists.")
        if reg_id and User.objects.filter(reg_id=reg_id).exists():
            raise APIError(409, "This registration ID is already assigned.")

        user = User.objects.create_user(
            email=email,
            password=password or None,
            full_name=full_name,
            reg_id=reg_id,
            role=role,
            tenant_id=tenant.pk,
            email_verified=email_verified,
            is_active=active,
            is_staff=role in (Role.REVIEWER, Role.COMMITTEE, Role.ADMIN),
            is_superuser=(role == Role.ADMIN),
        )
        profile, _ = UserProfile.objects.get_or_create(user=user)
        if _apply_profile_fields(profile, payload):
            profile.save()
        onboarding = ensure_onboarding(user)
        _apply_verification_status(onboarding, verification_status, actor, tenant, user, reason)
        onboarding.save()
        audit(request, "user.created", user.pk, reason=reason, role=role, email=email)
    return resource(user, user_data, status=201, location=f"/api/v1/admin/users/{user.pk}/")


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_roles(Role.ADMIN)
def user_detail(request, user_id):
    actor = request.portal_user
    require_permission(actor, STAFF_PERMISSION)
    tenant = institution(request)

    if request.method == "GET":
        user = get_object_or_404(_tenant_users(tenant), pk=user_id)
        return resource(user, user_data)

    payload = json_object(request, allowed=USER_UPDATE_ALLOWED)
    reason = text_value(payload, "reason", 500, required=False) or "Updated by institutional administrator."
    with transaction.atomic():
        user = get_object_or_404(_tenant_users(tenant).select_for_update(), pk=user_id)
        require_revision(request, user)
        before = user_data(user)
        updated_fields = []

        if "email" in payload:
            email = text_value(payload, "email", 254, required=True).lower()
            try:
                validate_email(email)
            except ValidationError:
                raise APIError(400, "Enter a valid email address.") from None
            if email != user.email:
                if User.objects.filter(email=email).exclude(pk=user.pk).exists():
                    raise APIError(409, "Another user already uses this email.")
                user.email = email
                updated_fields.append("email")

        if "full_name" in payload:
            user.full_name = text_value(payload, "full_name", 160, required=True)
            updated_fields.append("full_name")

        if "reg_id" in payload:
            reg_id = text_value(payload, "reg_id", 32, required=False).upper() or None
            if reg_id != user.reg_id:
                if reg_id and User.objects.filter(reg_id=reg_id).exclude(pk=user.pk).exists():
                    raise APIError(409, "Another user already holds this registration ID.")
                user.reg_id = reg_id
                updated_fields.append("reg_id")

        if "role" in payload:
            role = text_value(payload, "role", 24, required=True).lower()
            if role not in Role.values:
                raise APIError(400, f"role must be one of {', '.join(Role.values)}.")
            if user.pk == actor.pk and role != Role.ADMIN:
                raise APIError(409, "You cannot remove your own admin role while signed in.")
            if role != user.role:
                user.role = role
                user.is_staff = role in (Role.REVIEWER, Role.COMMITTEE, Role.ADMIN)
                user.is_superuser = role == Role.ADMIN
                updated_fields.extend(["role", "is_staff", "is_superuser"])

        if "active" in payload:
            active = payload.get("active")
            if type(active) is not bool:
                raise APIError(400, "active must be a boolean.")
            if user.pk == actor.pk and not active:
                raise APIError(409, "You cannot suspend your own active admin account.")
            if active != user.is_active:
                user.is_active = active
                user.session_revoked_before = timezone.now()
                updated_fields.extend(["is_active", "session_revoked_before"])

        if "email_verified" in payload:
            email_verified = payload.get("email_verified")
            if type(email_verified) is not bool:
                raise APIError(400, "email_verified must be a boolean.")
            if email_verified != user.email_verified:
                user.email_verified = email_verified
                updated_fields.append("email_verified")

        if updated_fields:
            user.save(update_fields=[*dict.fromkeys(updated_fields), "updated_at"])

        profile, _ = UserProfile.objects.get_or_create(user=user)
        if _apply_profile_fields(profile, payload):
            profile.save()

        if "verification_status" in payload:
            onboarding = OnboardingVerification.objects.select_for_update().filter(user=user).first() or ensure_onboarding(user)
            _apply_verification_status(onboarding, payload["verification_status"], actor, tenant, user, reason)
            onboarding.save()

        after = user_data(user)
        audit(request, "user.updated", user.pk, reason=reason, before=before, after=after)
    return resource(user, user_data)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def user_password(request, user_id):
    actor = request.portal_user
    require_permission(actor, STAFF_PERMISSION)
    tenant = institution(request)
    payload = json_object(request, allowed={"new_password", "revoke_sessions", "reason"})
    new_password = payload.get("new_password")
    if not isinstance(new_password, str) or not new_password or len(new_password) > 256:
        raise APIError(400, "new_password is required.")
    revoke_sessions = payload.get("revoke_sessions", True)
    if type(revoke_sessions) is not bool:
        raise APIError(400, "revoke_sessions must be a boolean.")
    reason = text_value(payload, "reason", 500, required=False) or "Password set by institutional administrator."

    with transaction.atomic():
        user = get_object_or_404(_tenant_users(tenant).select_for_update(), pk=user_id)
        require_revision(request, user)
        try:
            validate_password(new_password, user)
        except ValidationError as exc:
            raise APIError(400, " ".join(exc.messages)) from None
        user.set_password(new_password)
        update_fields = ["password", "updated_at"]
        if revoke_sessions:
            user.session_revoked_before = timezone.now()
            update_fields.append("session_revoked_before")
        user.save(update_fields=update_fields)
        audit(request, "user.password_reset", user.pk, reason=reason, revokedSessions=revoke_sessions)
    return resource(user, user_data)
