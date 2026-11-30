"""Approved source registry and deterministic conformance snapshot ingestion."""

import hashlib
import json
import re

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.documents.workflow import command, complete_command
from apps.identity.authentication import require_roles
from apps.identity.models import Role
from apps.institutions.operations import audit, date_value, institution, require_permission, require_revision, resource
from certischolar.api import APIError, json_object, page, text_value

from .agencies import host_matches, https_url
from .models import ScholarshipSource

SOURCE_PERMISSION = "marketplace.approve_source"
ITEM_FIELDS = {"external_id", "title", "category", "location", "benefit", "deadline", "URL"}


def active_sources(request, *, lock=False):
    rows = ScholarshipSource.objects.filter(institution=institution(request))
    return rows.select_for_update() if lock else rows


def source_data(row):
    return {
        "id": str(row.pk), "name": row.name, "sourceUrl": row.source_url, "kind": row.kind,
        "termsReference": row.terms_reference, "status": row.status, "updatedAt": row.updated_at.isoformat(),
        "expiresOn": row.expires_on.isoformat() if row.expires_on else None,
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def source_collection(request):
    if request.method == "GET":
        return page(request, active_sources(request), source_data)
    data = json_object(request, allowed={"name", "source_url", "kind", "terms_reference"})
    name = text_value(data, "name", 160, required=True)
    url, _ = https_url(text_value(data, "source_url", 500, required=True))
    terms = text_value(data, "terms_reference", 200, required=True)
    kind = text_value(data, "kind", 16, required=True)
    if kind not in {"API", "FEED", "PUBLIC_PAGE"}:
        raise APIError(400, "Choose API, FEED, or PUBLIC_PAGE.")
    with transaction.atomic():
        tenant = institution(request, lock=True)
        existing = command(request, "new-scholarship-source", data)
        if existing and existing.resource_id:
            row = get_object_or_404(active_sources(request), pk=existing.resource_id)
        else:
            if active_sources(request).filter(source_url=url).exists():
                raise APIError(409, "This source URL is already registered.")
            row = ScholarshipSource.objects.create(
                institution=tenant, name=name, source_url=url, terms_reference=terms, kind=kind,
                created_by=request.portal_user,
            )
            audit(request, "source.proposed", row.pk)
            complete_command(existing, row.pk)
    return resource(row, source_data, status=201, location=f"/api/v1/sources/{row.pk}/")


@require_GET
@require_roles(Role.ADMIN)
def source_detail(request, source_id):
    return resource(get_object_or_404(active_sources(request), pk=source_id), source_data)


@csrf_exempt
@require_POST
@require_roles(Role.ADMIN)
def source_transition(request, source_id):
    require_permission(request.portal_user, SOURCE_PERMISSION)
    body = json_object(request, allowed={"action", "reason", "expires_on"})
    action = text_value(body, "action", 10, required=True)
    reason = text_value(body, "reason", 500, required=True)
    with transaction.atomic():
        row = get_object_or_404(active_sources(request, lock=True), pk=source_id)
        require_revision(request, row)
        if action == "APPROVE" and row.status in {ScholarshipSource.Status.PROPOSED, ScholarshipSource.Status.SUSPENDED}:
            if request.portal_user.pk == row.created_by_id:
                raise APIError(403, "A source author cannot approve their own access request.")
            expiry = date_value(body.get("expires_on"), "expires_on")
            if expiry <= timezone.localdate():
                raise APIError(400, "Source approval must expire in the future.")
            row.status, row.expires_on, row.approved_by = ScholarshipSource.Status.APPROVED, expiry, request.portal_user
        elif action == "SUSPEND" and row.status == ScholarshipSource.Status.APPROVED:
            row.status = ScholarshipSource.Status.SUSPENDED
        else:
            raise APIError(409, "That source transition is unavailable.")
        row.save(update_fields=["status", "expires_on", "approved_by", "updated_at"])
        audit(request, f"source.{action.lower()}", row.pk, reason=reason)
    return resource(row, source_data)


def normalize_items(row, items):
    if not isinstance(items, list) or len(items) > 100:
        raise APIError(400, "Supply a snapshot containing at most 100 canonical rows.")
    results = {}
    _, source_host = https_url(row.source_url)
    for item in items:
        if not isinstance(item, dict) or set(item) != ITEM_FIELDS:
            raise APIError(400, "Each item must contain the canonical listing fields.")
        key = text_value(item, "external_id", 80, required=True)
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", key) or key in results:
            raise APIError(400, "Each row must have a distinct provider identifier.")
        url, host = https_url(text_value(item, "URL", 500, required=True))
        if not host_matches(host, source_host.removeprefix("www.")):
            raise APIError(400, "Listing URLs must stay within the approved source domain.")
        results[key] = {
            "externalId": key, "title": text_value(item, "title", 200, required=True),
            "category": text_value(item, "category", 64, required=True),
            "location": text_value(item, "location", 120, required=True),
            "benefit": text_value(item, "benefit", 200, required=True),
            "deadline": date_value(item["deadline"], "deadline").isoformat(), "url": url,
        }
    return results


def snapshot_data(snapshot, *, include_items=False):
    data = {
        "id": str(snapshot.pk), "sourceId": str(snapshot.source_id), "mode": "SANDBOX",
        "checksum": snapshot.checksum, "changes": snapshot.changes, "createdAt": snapshot.created_at.isoformat(),
    }
    if include_items:
        data["items"] = list(snapshot.payload.values())
    return data


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_roles(Role.ADMIN)
def source_snapshots(request, source_id):
    if request.method == "GET":
        row = get_object_or_404(active_sources(request), pk=source_id)
        return page(request, row.snapshots.defer("payload"), snapshot_data)
    if not (settings.DEBUG and settings.SOURCE_INGESTION_SANDBOX and institution(request).sandbox_only):
        raise APIError(404, "Snapshot fixtures require a synthetic source sandbox.")
    require_permission(request.portal_user, SOURCE_PERMISSION)
    data = json_object(request, allowed={"items", "schema_version"})
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise APIError(400, "Provide canonical schema_version 1.")
    with transaction.atomic():
        row = get_object_or_404(active_sources(request, lock=True), pk=source_id)
        if row.status != ScholarshipSource.Status.APPROVED or row.expires_on is None or row.expires_on < timezone.localdate():
            raise APIError(409, "The sandbox importer requires current source approval.")
        payload = normalize_items(row, data.get("items"))
        checksum = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        previous = row.snapshots.first()
        if previous and previous.checksum == checksum:
            return JsonResponse(snapshot_data(previous, include_items=True))
        before = previous.payload if previous else {}
        snapshot = row.snapshots.create(
            checksum=checksum, payload=payload, created_by=request.portal_user, changes={
                "added": sorted(payload.keys() - before.keys()), "removed": sorted(before.keys() - payload.keys()),
                "updated": sorted(key for key in payload.keys() & before.keys() if payload[key] != before[key]),
            },
        )
        audit(request, "source.synthetic_snapshot_imported", snapshot.pk, sourceId=str(row.pk), checksum=checksum)
    response = JsonResponse(snapshot_data(snapshot, include_items=True), status=201)
    response["Location"] = f"/api/v1/sources/{row.pk}/snapshots/{snapshot.pk}/"
    return response


@require_GET
@require_roles(Role.ADMIN)
def source_snapshot(request, source_id, snapshot_id):
    row = get_object_or_404(active_sources(request), pk=source_id)
    return JsonResponse(snapshot_data(get_object_or_404(row.snapshots.all(), pk=snapshot_id), include_items=True))
