"""Admin Glazzarto-style onboarding verification queue, slide-over drawer inspection, and staff provisioning."""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.identity.account_views import ensure_onboarding, profile_payload
from apps.identity.authentication import require_roles
from apps.identity.models import OnboardingVerification, Role, User, UserProfile
from apps.marketplace.models import PublisherAgency
from apps.notifications.models import EmailOutbox
from apps.notifications.publisher import queue_email_notification
from certischolar.api import APIError, json_object, page, text_value

from .operations import audit, institution, require_permission

STAFF_PERMISSION = "institutions.manage_staff"


def _verification_row(row: OnboardingVerification) -> dict:
    user = row.user
    profile = UserProfile.objects.filter(user=user).first()
    return {
        **row.to_summary(include_ocr=False),
        "user": {
            "id": str(user.pk),
            "email": user.email,
            "fullName": user.full_name,
            "regId": user.reg_id or "",
            "role": user.role,
            "createdAt": user.created_at.isoformat(),
            "department": profile.department if profile else "",
            "organisationName": profile.organisation_name if profile else "",
        },
    }


@require_GET
@require_roles(Role.ADMIN)
def verifications_list(request):
    actor = request.portal_user
    tenant = institution(request)
    rows = OnboardingVerification.objects.filter(user__tenant_id=tenant.pk).select_related("user").order_by(
        "-submitted_at", "-updated_at"
    )
    if status := text_value(request.GET, "status", 24).lower():
        if status not in OnboardingVerification.Status.values:
            raise APIError(400, "Invalid onboarding status filter.")
        rows = rows.filter(status=status)
    if role := text_value(request.GET, "role", 24).lower():
        if role not in Role.values:
            raise APIError(400, "Invalid role filter.")
        rows = rows.filter(user__role=role)
    if search := text_value(request.GET, "search", 120):
        rows = rows.filter(user__full_name__icontains=search) | rows.filter(user__email__icontains=search)
    return page(request, rows, _verification_row)


@require_GET
@require_roles(Role.ADMIN)
def verification_detail(request, user_id):
    tenant = institution(request)
    target = get_object_or_404(User, pk=user_id, tenant_id=tenant.pk)
    return JsonResponse(profile_payload(target))


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def verification_decision(request, user_id):
    actor = request.portal_user
    data = json_object(request, allowed={"action", "reason", "notes"})
    action = text_value(data, "action", 24, required=True).upper()
    reason = text_value(data, "reason", 800, required=action == "REJECT")
    notes = text_value(data, "notes", 800, required=False)
    if action not in {"APPROVE", "REQUEST_REUPLOAD", "REJECT"}:
        raise APIError(400, "Choose APPROVE, REQUEST_REUPLOAD, or REJECT.")
    if action == "REQUEST_REUPLOAD" and not reason:
        reason = notes or "Administrator granted document re-upload access. Please upload a clearer scan for review."

    tenant = institution(request)
    now = timezone.now()
    with transaction.atomic():
        target = get_object_or_404(User, pk=user_id, tenant_id=tenant.pk)
        onboarding = OnboardingVerification.objects.select_for_update().filter(user=target).first() or ensure_onboarding(target)
        if action == "APPROVE":
            onboarding.status = OnboardingVerification.Status.VERIFIED
            onboarding.kyc_status = OnboardingVerification.KycStatus.APPROVED
            onboarding.rejection_reason = ""
            if target.role == Role.AGENCY:
                PublisherAgency.objects.filter(institution=tenant, owner=target).update(
                    status=PublisherAgency.Status.VERIFIED,
                    verified_at=now,
                    expires_on=(now + timedelta(days=365)).date(),
                )
        elif action == "REQUEST_REUPLOAD":
            onboarding.status = OnboardingVerification.Status.REJECTED
            onboarding.kyc_status = OnboardingVerification.KycStatus.ACTION_REQUIRED
            onboarding.rejection_reason = reason
        else:
            onboarding.status = OnboardingVerification.Status.REJECTED
            onboarding.kyc_status = OnboardingVerification.KycStatus.REJECTED
            onboarding.rejection_reason = reason

        onboarding.reviewer_notes = notes or reason
        onboarding.reviewed_by = actor
        onboarding.reviewed_at = now
        onboarding.save()
        audit(
            request,
            f"onboarding.{action.lower()}",
            target.pk,
            reason=reason or notes,
            role=target.role,
        )
        portal_map = {
            Role.STUDENT: getattr(settings, "STUDENT_PORTAL_URL", "") or "https://student.certischolar.company",
            Role.REVIEWER: getattr(settings, "REVIEWER_PORTAL_URL", "") or "https://reviewer.certischolar.company",
            Role.COMMITTEE: getattr(settings, "COMMITTEE_PORTAL_URL", "") or "https://committee.certischolar.company",
            Role.AGENCY: "https://agency.certischolar.company",
            Role.ADMIN: "https://admin.certischolar.company",
        }
        portal_base = (portal_map.get(target.role) or "https://certischolar.company").rstrip("/")
        if action == "REQUEST_REUPLOAD":
            tpl_name = "onboarding_reupload"
            tpl_url = f"{portal_base}/#/onboarding"
            tpl_title = reason
        elif action == "APPROVE":
            tpl_name = "onboarding_approved"
            tpl_url = f"{portal_base}/#/apply" if target.role == Role.STUDENT else f"{portal_base}/#/"
            tpl_title = "Approved"
        else:
            tpl_name = "onboarding_rejected"
            tpl_url = f"{portal_base}/#/onboarding"
            tpl_title = reason
        queue_email_notification(
            to_email=target.email,
            template_name=tpl_name,
            recipient_name=target.full_name,
            scheme_title=tpl_title,
            portal_url=tpl_url,
            tenant_id=tenant.pk,
            priority=EmailOutbox.PRIORITY_CRITICAL,
        )

    return JsonResponse(profile_payload(target))


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def provision_staff(request):
    """Allow Institutional Admin to provision a Reviewer or Committee account directly."""
    actor = request.portal_user
    require_permission(actor, STAFF_PERMISSION)
    data = json_object(request, allowed={"email", "fullName", "role", "department", "designation", "preVerify"})
    email = text_value(data, "email", 254, required=True).lower()
    full_name = text_value(data, "fullName", 160, required=True)
    role = text_value(data, "role", 24, required=True).lower()
    department = text_value(data, "department", 120, required=False)
    designation = text_value(data, "designation", 120, required=False)
    pre_verify = bool(data.get("preVerify", False))
    if role not in (Role.REVIEWER, Role.COMMITTEE):
        raise APIError(400, "Role must be reviewer or committee.")
    tenant = institution(request)
    if User.objects.filter(email=email).exists():
        raise APIError(409, "An account with this email already exists.")

    now = timezone.now()
    with transaction.atomic():
        user = User.objects.create_user(
            email=email,
            password=None,
            full_name=full_name,
            role=role,
            tenant_id=tenant.pk,
            email_verified=True,
            is_staff=True,
            is_active=True,
        )
        UserProfile.objects.create(user=user, department=department, designation=designation)
        OnboardingVerification.objects.create(
            user=user,
            status=OnboardingVerification.Status.VERIFIED if pre_verify else OnboardingVerification.Status.PENDING,
            kyc_status=OnboardingVerification.KycStatus.APPROVED if pre_verify else OnboardingVerification.KycStatus.UNVERIFIED,
            reviewed_by=actor if pre_verify else None,
            reviewed_at=now if pre_verify else None,
        )
        audit(request, "staff.provisioned", user.pk, role=role, preVerified=pre_verify)
    return JsonResponse(profile_payload(user), status=201)
