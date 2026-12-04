"""Shared validation & normalization helpers for rich scheme banners, document checklists, and custom steps."""

from __future__ import annotations

import ipaddress
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email

from apps.documents.models import DocumentType
from certischolar.api import APIError, text_value

ALLOWED_CUSTOM_FIELD_TYPES = {"text", "textarea", "number", "date", "select", "checkbox", "file"}
ALLOWED_FORMATS = {"PDF", "JPG", "PNG", "WEBP"}
SAFE_LOCAL_IMAGE_RE = re.compile(r"^/images/[a-zA-Z0-9._-]{1,120}\.(?:jpg|jpeg|png|webp)$", re.I)
MEDIA_PATH_RE = re.compile(r"^/api/v1/schemes/media/[0-9a-f-]{36}/$", re.I)


def validate_scheme_image_url(raw) -> str:
    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        raise APIError(400, "image_url must be a string.")
    value = raw.strip()
    if not value:
        return ""
    if len(value) > 500:
        raise APIError(400, "image_url must be at most 500 characters.")
    if SAFE_LOCAL_IMAGE_RE.fullmatch(value) or MEDIA_PATH_RE.fullmatch(value):
        return value
    try:
        URLValidator(schemes=["https"])(value)
        pieces = urlsplit(value)
        host = pieces.hostname or ""
        if not host or "." not in host or pieces.username is not None or pieces.password is not None or pieces.fragment:
            raise ValueError
        ipaddress.ip_address(host)
    except (ValidationError, ValueError) as exc:
        # ip_address raises ValueError for valid domain names, which we allow!
        if isinstance(exc, ValueError) and "." in (urlsplit(value).hostname or ""):
            try:
                URLValidator(schemes=["https"])(value)
                pieces = urlsplit(value)
                if not pieces.username and not pieces.password and not pieces.fragment:
                    return value
            except ValidationError:
                pass
        raise APIError(400, "image_url must be an uploaded banner path, preset /images/... asset, or public https:// URL.") from None
    raise APIError(400, "image_url cannot use raw IP addresses.")


def normalize_string_list(raw, *, field: str, max_items: int = 12, item_limit: int = 160) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > max_items:
        raise APIError(400, f"{field} must be a list of at most {max_items} items.")
    cleaned: list[str] = []
    for item in raw:
        val = text_value({"v": item}, "v", item_limit, required=False)
        if val and val not in cleaned:
            cleaned.append(val)
    return cleaned


def normalize_required_documents(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 20:
        raise APIError(400, "required_documents must be a list of at most 20 documents.")
    out: list[dict] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise APIError(400, "Each required_documents entry must be an object.")
        doc_type = text_value(item, "docType", 32, required=False) or text_value(item, "doc_type", 32, required=False) or DocumentType.OTHER_DOCUMENT
        if doc_type not in DocumentType.values:
            raise APIError(400, f"Unsupported document type '{doc_type}' in required_documents.")
        doc_label = text_value(item, "label", 80, required=True)
        custom_label = text_value(item, "customLabel", 80, required=False) or text_value(item, "custom_label", 80, required=False)
        entry_id = text_value(item, "id", 64, required=False) or f"doc_{idx + 1}"
        entry_id = re.sub(r"[^a-z0-9_-]+", "_", entry_id.lower()).strip("_") or f"doc_{idx + 1}"
        if entry_id in seen:
            entry_id = f"{entry_id}_{idx + 1}"
        seen.add(entry_id)
        required_flag = bool(item.get("required", True))
        reason = text_value(item, "reason", 240, required=False)
        instructions = text_value(item, "instructions", 240, required=False)
        fmts_raw = item.get("acceptedFormats") if isinstance(item.get("acceptedFormats"), list) else ["PDF", "JPG", "PNG"]
        fmts = [str(f).upper() for f in fmts_raw if str(f).upper() in ALLOWED_FORMATS] or ["PDF", "JPG", "PNG"]
        out.append({
            "id": entry_id,
            "docType": doc_type,
            "label": doc_label,
            "customLabel": custom_label or (doc_label if doc_type == DocumentType.OTHER_DOCUMENT else ""),
            "required": required_flag,
            "reason": reason,
            "instructions": instructions,
            "acceptedFormats": fmts,
        })
    return out


def normalize_custom_steps(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 6:
        raise APIError(400, "custom_steps supports up to 6 optional steps.")
    steps: list[dict] = []
    seen_step_ids: set[str] = set()
    for s_idx, step in enumerate(raw):
        if not isinstance(step, dict):
            raise APIError(400, "Each custom step must be an object.")
        title = text_value(step, "title", 80, required=True)
        description = text_value(step, "description", 240, required=False)
        raw_sid = text_value(step, "id", 48, required=False) or f"step_{s_idx + 1}"
        sid = re.sub(r"[^a-z0-9_-]+", "_", raw_sid.lower()).strip("_") or f"step_{s_idx + 1}"
        if sid in seen_step_ids:
            sid = f"{sid}_{s_idx + 1}"
        seen_step_ids.add(sid)

        raw_fields = step.get("fields")
        if raw_fields is None:
            raw_fields = []
        if not isinstance(raw_fields, list) or len(raw_fields) > 15:
            raise APIError(400, "Each custom step supports up to 15 fields.")
        fields: list[dict] = []
        seen_keys: set[str] = set()
        for f_idx, fld in enumerate(raw_fields):
            if not isinstance(fld, dict):
                raise APIError(400, "Each custom field must be an object.")
            f_label = text_value(fld, "label", 80, required=True)
            f_type = text_value(fld, "type", 24, required=False) or "text"
            if f_type not in ALLOWED_CUSTOM_FIELD_TYPES:
                raise APIError(400, f"Unsupported custom field type '{f_type}'.")
            raw_key = text_value(fld, "key", 48, required=False) or f_label
            f_key = re.sub(r"[^a-z0-9_]+", "_", raw_key.lower()).strip("_")[:48] or f"field_{f_idx + 1}"
            if f_key in seen_keys:
                f_key = f"{f_key[:40]}_{f_idx + 1}"
            seen_keys.add(f_key)
            placeholder = text_value(fld, "placeholder", 140, required=False)
            help_text = text_value(fld, "helpText", 200, required=False)
            required_flag = bool(fld.get("required", False))
            options: list[str] = []
            if f_type == "select":
                options = normalize_string_list(fld.get("options"), field="field options", max_items=20, item_limit=60)
                if not options:
                    raise APIError(400, f"Dropdown field '{f_label}' requires at least one option.")
            fields.append({
                "key": f_key,
                "label": f_label,
                "type": f_type,
                "required": required_flag,
                "placeholder": placeholder,
                "helpText": help_text,
                "options": options,
            })
        steps.append({
            "id": sid,
            "title": title,
            "description": description,
            "fields": fields,
        })
    return steps


def validate_optional_email(raw) -> str:
    if raw is None or raw == "":
        return ""
    value = text_value({"e": raw}, "e", 254, required=False).lower()
    if not value:
        return ""
    try:
        validate_email(value)
    except ValidationError:
        raise APIError(400, "contact_email must be a valid email address.") from None
    return value


def validate_custom_responses(custom_steps: list[dict], responses: dict | None, *, require_fields: bool = False) -> dict:
    if not responses:
        responses = {}
    if not isinstance(responses, dict):
        raise APIError(400, "custom_responses must be a JSON object.")
    cleaned: dict = {}
    missing: list[str] = []
    field_map = {
        fld["key"]: fld
        for step in (custom_steps or [])
        for fld in (step.get("fields") or [])
        if isinstance(fld, dict) and fld.get("key")
    }
    for key, fld in field_map.items():
        val = responses.get(key)
        ftype = fld.get("type", "text")
        if ftype == "checkbox":
            checked = bool(val) if val is not None else False
            if require_fields and fld.get("required") and not checked:
                missing.append(fld["label"])
            if val is not None:
                cleaned[key] = checked
            continue
        if ftype == "file":
            # File responses store optional uploaded document filename/reference; actual binary lives on Document.
            text = str(val).strip()[:200] if val not in (None, "") else ""
            if text:
                cleaned[key] = text
            continue
        if val in (None, ""):
            if require_fields and fld.get("required"):
                missing.append(fld["label"])
            continue
        if ftype == "number":
            try:
                num = float(val)
            except (TypeError, ValueError):
                raise APIError(400, f"'{fld['label']}' must be a valid number.") from None
            cleaned[key] = int(num) if num.is_integer() else round(num, 4)
        elif ftype == "select":
            text = str(val).strip()[:80]
            if fld.get("options") and text not in fld["options"]:
                raise APIError(400, f"Select a valid option for '{fld['label']}'.")
            cleaned[key] = text
        else:
            cleaned[key] = str(val).strip()[:2000]
    if missing:
        raise APIError(400, f"Complete required custom fields: {', '.join(missing)}.")
    return cleaned


def safe_banner_filename(name: str) -> str:
    return PurePosixPath((name or "banner").replace("\\", "/")).name[:200] or "banner.png"
