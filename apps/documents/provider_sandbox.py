"""Local DigiLocker-class authorization and issued-record fixtures."""

import base64
import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from apps.identity.authentication import require_roles
from apps.identity.models import Role
from certischolar.api import APIError, json_object, page, text_value, uuid_value

from .models import ApplicationStatus, SandboxVerification
from .views import scoped_document
from .workflow import REVIEW_STATES, accessible_application, event, latest_document

FIXTURES = {
    "MATCH": "SIMULATED_MATCH",
    "MISMATCH": "SIMULATED_MISMATCH",
    "NOT_FOUND": "NOT_FOUND",
    "INVALID_INPUT": "INVALID_INPUT",
    "UNAVAILABLE": "SOURCE_UNAVAILABLE",
    "TIMEOUT": "TIMEOUT",
    "RATE_LIMIT": "RATE_LIMIT",
    "MALFORMED": "MALFORMED_RESPONSE",
}


def enabled():
    if not (settings.DEBUG and settings.DOCUMENT_VERIFICATION_SANDBOX):
        raise APIError(404, "Verification sandbox is unavailable.")


def hash_value(value):
    return hashlib.sha256(value.encode()).hexdigest()


def pkce(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def check_data(attempt):
    return {
        "id": str(attempt.pk), "consentId": str(attempt.consent_id), "source": "DIGILOCKER_NAD",
        "mode": "SIMULATED", "authoritative": False, "outcome": attempt.outcome or "PENDING",
        "expiresAt": attempt.expires_at.isoformat(),
        "completedAt": attempt.completed_at.isoformat() if attempt.completed_at else None,
    }


def require_active_consent(app, document, consent):
    current = latest_document(app, document.doc_type)
    if (
        consent.revoked_at or consent.consent_expires_at <= timezone.now()
        or app.status not in REVIEW_STATES | {ApplicationStatus.DRAFT} or not current or current.pk != document.pk
        or consent.document_sha256 != document.sha256_checksum
    ):
        raise APIError(409, "This check requires active consent for the current document version.")


def checked_attempt(request, document, attempt_id, state):
    app = accessible_application(request, document.application_id, lock=True)
    run = get_object_or_404(
        SandboxVerification.objects.select_for_update(of=("self",)).select_related("consent"),
        pk=attempt_id, consent__document=document,
    )
    require_active_consent(app, document, run.consent)
    if run.expires_at <= timezone.now() or run.completed_at:
        raise APIError(409, "This authorization is expired or consumed.")
    if not secrets.compare_digest(run.state_hash, hash_value(state)):
        raise APIError(400, "The authorization state is invalid.")
    return app, run


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.STUDENT, Role.REVIEWER, Role.ADMIN)
def provider_checks(request, document_id):
    enabled()
    document = scoped_document(request, document_id)
    if request.method == "GET":
        return page(request, SandboxVerification.objects.filter(consent__document=document), check_data)
    if request.portal_user.role != Role.STUDENT:
        raise APIError(403, "The owner starts the provider authorization.")
    data = json_object(request, allowed={"consent_id", "fixture"})
    consent_id = uuid_value(data.get("consent_id"), "consent_id")
    fixture = text_value(data, "fixture", 24, required=True)
    if fixture not in FIXTURES:
        raise APIError(400, "Choose a supported sandbox scenario.")
    with transaction.atomic():
        app = accessible_application(request, document.application_id, lock=True)
        consent = get_object_or_404(document.source_checks, pk=consent_id, source="DIGILOCKER_NAD")
        require_active_consent(app, document, consent)
        attempts = consent.sandbox_checks
        if attempts.count() >= 10:
            raise APIError(409, "This consent grant has reached the sandbox attempt limit.")
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        run = attempts.create(
            fixture=fixture, state_hash=hash_value(state), verifier=verifier, challenge=pkce(verifier),
            expires_at=min(consent.consent_expires_at, timezone.now() + timedelta(minutes=10)),
        )
        event(request, app, "document.simulated_authorization_started", check_id=str(run.pk))
    path = f"/api/v1/documents/{document_id}/provider-checks/{run.pk}/"
    return JsonResponse({
        **check_data(run), "state": state, "codeChallenge": run.challenge, "codeChallengeMethod": "S256",
        "authorizationPath": path + "sandbox-authorize/", "completionPath": path + "complete/",
    }, status=201)


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def sandbox_authorize(request, document_id, attempt_id):
    enabled()
    document = scoped_document(request, document_id)
    data = json_object(request, allowed={"state", "code_challenge", "authorize"})
    state = text_value(data, "state", 86, required=True)
    challenge = text_value(data, "code_challenge", 43, required=True)
    if data.get("authorize") is not True:
        raise APIError(400, "Authorize the synthetic sandbox disclosure.")
    with transaction.atomic():
        _, run = checked_attempt(request, document, attempt_id, state)
        if run.code_hash or not secrets.compare_digest(run.challenge.encode(), challenge.encode()):
            raise APIError(409, "This code challenge is invalid or has already issued an authorization code.")
        code = secrets.token_urlsafe(32)
        run.code_hash = hash_value(code)
        run.save(update_fields=["code_hash"])
    return JsonResponse({"mode": "SIMULATED", "code": code, "state": state})


@csrf_exempt
@require_POST
@require_roles(Role.STUDENT)
def complete_provider_check(request, document_id, attempt_id):
    enabled()
    document = scoped_document(request, document_id)
    data = json_object(request, allowed={"state", "code"})
    state = text_value(data, "state", 86, required=True)
    code = text_value(data, "code", 86, required=True)
    with transaction.atomic():
        app, run = checked_attempt(request, document, attempt_id, state)
        if not secrets.compare_digest(run.code_hash, hash_value(code)) or pkce(run.verifier) != run.challenge:
            raise APIError(400, "The authorization code or PKCE verification is invalid.")
        run.code_hash = run.verifier = ""
        run.outcome = FIXTURES[run.fixture]
        run.completed_at = timezone.now()
        run.save(update_fields=["code_hash", "verifier", "outcome", "completed_at"])
        event(request, app, "document.simulated_verification_completed", check_id=str(run.pk), outcome=run.outcome)
    return JsonResponse(check_data(run))
