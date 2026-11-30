"""HTTP boundaries shared by the versioned Django APIs."""

import json
import logging
import re
import time
import uuid
from http import HTTPStatus

from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse

INVALID_DATABASE_TEXT = re.compile(r"[\x00\ud800-\udfff]")


class APIError(Exception):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code or HTTPStatus(status).name.lower()


def error_response(request, status, message, code=None):
    return JsonResponse(
        {"error": message, "code": code or HTTPStatus(status).name.lower(), "requestId": request.request_id},
        status=status,
    )


class APIBoundaryMiddleware:
    logger = logging.getLogger("certischolar.api")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not self.is_api(request):
            return self.get_response(request)
        started = time.monotonic()
        request.request_id = uuid.uuid4().hex
        response = self.get_response(request)
        if response.status_code >= 400:
            content_type = response.get("Content-Type", "").split(";", 1)[0]
            if content_type == "application/json" and not response.streaming:
                payload = json.loads(response.content)
                if isinstance(payload, dict):
                    payload.setdefault("error", HTTPStatus(response.status_code).phrase)
                    payload.setdefault("code", HTTPStatus(response.status_code).name.lower())
                    payload.setdefault("requestId", request.request_id)
                    response.content = json.dumps(payload)
                    response["Content-Length"] = str(len(response.content))
            else:
                status = response.status_code
                replacement = error_response(request, status, HTTPStatus(status).phrase)
                for name, value in response.items():
                    if name.lower().startswith("access-control-") or name in {"Allow", "Vary", "Retry-After"}:
                        replacement[name] = value
                response = replacement
        response["X-Request-ID"] = request.request_id
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        match = request.resolver_match
        self.logger.info(
            "api_request request_id=%s route=%s method=%s status=%d duration_ms=%d",
            request.request_id, match.view_name if match else "unmatched", request.method,
            response.status_code, (time.monotonic() - started) * 1000,
        )
        return response

    def process_exception(self, request, exception):
        if not self.is_api(request):
            return None
        if isinstance(exception, APIError):
            return error_response(request, exception.status, str(exception), exception.code)
        if isinstance(exception, RequestDataTooBig):
            return error_response(request, 413, "The request body exceeds the size limit.")
        return None

    @staticmethod
    def is_api(request):
        return request.path_info.startswith(("/api/v1/", "/internal/v1/"))


def json_object(request, *, allowed, empty=False):
    if request.content_type != "application/json" and not (empty and request.META.get("CONTENT_LENGTH") in (None, "", "0")):
        raise APIError(415, "Content-Type must be application/json.")
    raw = request.read(65_537)
    if len(raw) > 65_536:
        raise APIError(413, "JSON bodies are limited to 64 KiB.")
    try:
        data = json.loads(raw) if raw or not empty else {}
    except (UnicodeError, ValueError, RecursionError):
        raise APIError(400, "The request body must be valid JSON.") from None
    if not isinstance(data, dict) or data.keys() - set(allowed):
        raise APIError(400, "The request body contains unsupported fields or is not an object.")
    return data


def is_database_text(value):
    return INVALID_DATABASE_TEXT.search(value) is None


def text_value(data, field, limit, *, required=False):
    value = data.get(field, "")
    if not isinstance(value, str) or len(value.strip()) > limit or not is_database_text(value):
        raise APIError(400, f"{field} must be text of at most {limit} characters.")
    value = value.strip()
    if required and not value:
        raise APIError(400, f"{field} is required.")
    return value


def uuid_value(value, field):
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError):
        raise APIError(400, f"{field} must be a UUID.") from None


def page(request, queryset, serialize):
    try:
        limit = int(request.GET.get("limit", 50))
        offset = int(request.GET.get("offset", 0))
    except (TypeError, ValueError):
        raise APIError(400, "limit and offset must be integers.") from None
    if not 1 <= limit <= 100 or not 0 <= offset <= 10_000:
        raise APIError(400, "Use limit 1 to 100 and offset 0 to 10000.")
    entries = list(queryset[offset:offset + limit + 1])
    return JsonResponse({
        "results": [serialize(row) for row in entries[:limit]],
        "count": queryset.count(),
        "nextOffset": offset + limit if len(entries) > limit and offset + limit <= 10_000 else None,
    })


def idempotency_key(request):
    key = request.headers.get("Idempotency-Key", "")
    if key and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key):
        raise APIError(400, "Idempotency-Key must contain 1 to 128 letters, digits or ._:- characters.")
    return key
