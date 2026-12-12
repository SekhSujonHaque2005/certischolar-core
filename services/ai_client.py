"""HTTPS integration client for certischolar-ai Space with deterministic & HF fallback."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import time
from urllib import error as urlerror
from urllib import request as urlrequest

from django.conf import settings

LOGGER = logging.getLogger(__name__)
HF_API_URL = "https://router.huggingface.co/v1/chat/completions"
GEMINI_DIRECT_MODELS = ("gemini-2.5-flash", "gemini-flash-latest", "gemini-3-flash-preview")

_SPACE_CIRCUIT: dict[str, float] = {}

DEFAULT_DRAFT_TEMPLATES = {
    "profile_bio": "Dedicated academic participant maintaining verified credentials for CertiScholar scholarship evaluation.",
    "profile_suggestions": "- Complete identity document onboarding verification.\n- Fill academic percentage, department, and income thresholds.\n- Keep residential state and contact number up to date.",
    "student_statement": "I am submitting this scholarship application supported by verified academic transcripts and household income documentation.",
    "application_tips": "1. Upload legible PDFs or sharp high-contrast scans.\n2. Ensure declared percentage and income align exactly with certificates.\n3. Verify institutional onboarding status before final submission.",
    "appeal_draft": "I respectfully request re-evaluation of this application with the newly uploaded supporting records.",
    "clarification_reply": "Thank you for your review note. I have confirmed the supporting details and attached clear documentation.",
    "scheme_description": "Institutional scholarship program providing merit and financial aid under transparent committee governance.",
    "scheme_eligibility": "- Verified active enrollment.\n- Satisfies published academic merit and family income thresholds.\n- Authentic supporting documents verified via OCR.",
    "scheme_benefits": "Selected scholars receive governed tuition fee waivers or stipends credited against institutional fee schedules.",
    "opportunity_description": "Verified external CSR fellowship supporting qualifying students with transparent milestone tracking.",
    "agency_bio": "Verified external scholarship partner committed to transparent merit and need-based student support.",
    "review_summary": "Document scan, OCR extraction, and signature checks reviewed against scheme eligibility policy.",
    "rejection_reason": "The submission does not satisfy published eligibility criteria or verifiable document requirements.",
    "reupload_note": "Please upload a complete, legible color scan showing the full header, seal, and registration number.",
    "committee_rationale": "Evaluated against rubric score, policy quota seats, and calibrated risk screening.",
    "onboarding_verify_note": "Identity and authority documentation inspected against OCR extraction.",
    "document_requirement_reason": "Required to verify applicant eligibility, authentic records, and compliance under institutional scholarship guidelines.",
    "scheme_audience": "Enrolled students meeting published academic merit, attendance, and financial need thresholds.",
    "custom_step_prompt": "Provide accurate supporting details matching your official academic and institutional records.",
}


def _headers(*, include_hf_auth: bool = False) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "CertiScholar-Core/1.0"}
    if secret := getattr(settings, "AI_SERVICE_SECRET", ""):
        headers["X-AI-Service-Secret"] = secret
    if include_hf_auth:
        base = getattr(settings, "AI_SPACE_URL", "")
        if ".hf.space" in base and (hf_token := getattr(settings, "HF_API_TOKEN", "")):
            headers["Authorization"] = f"Bearer {hf_token}"
    return headers


def _valid_base_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        return ""
    if match := re.fullmatch(r"https?://huggingface\.co/spaces/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)", url):
        owner = match.group(1).lower().replace("_", "-")
        space = match.group(2).lower().replace("_", "-")
        return f"https://{owner}-{space}.hf.space"
    return url


def _space_circuit_open(base: str) -> bool:
    if getattr(settings, "TESTING", False):
        return False
    return time.monotonic() < _SPACE_CIRCUIT.get(base, 0.0)


def _trip_space_circuit(base: str, seconds: float = 20.0) -> None:
    if not getattr(settings, "TESTING", False):
        _SPACE_CIRCUIT[base] = time.monotonic() + seconds


def _space_post(
    base: str,
    path: str,
    *,
    body: bytes,
    content_type: str,
    timeout: int,
    log_tag: str,
) -> dict | None:
    if _space_circuit_open(base):
        return None
    private_space = os.getenv("HF_SPACE_PRIVATE", "").strip().lower() in {"1", "true", "yes"}
    include_hf_auth = private_space and ".hf.space" in base and bool(getattr(settings, "HF_API_TOKEN", ""))
    max_attempts = 2
    for attempt in range(max_attempts):
        req = urlrequest.Request(
            f"{base}{path}",
            data=body,
            headers={**_headers(include_hf_auth=include_hf_auth), "Content-Type": content_type},
            method="POST",
        )
        try:
            with urlrequest.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                _SPACE_CIRCUIT.pop(base, None)
                return json.loads(raw) if raw else {}
        except urlerror.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(300).decode("utf-8", errors="ignore")
            except Exception:
                pass
            is_secret_err = "Invalid AI service secret" in detail
            if (
                exc.code in {401, 403}
                and ".hf.space" in base
                and not include_hf_auth
                and not is_secret_err
                and getattr(settings, "HF_API_TOKEN", "")
                and attempt + 1 < max_attempts
            ):
                include_hf_auth = True
                continue
            if exc.code in {502, 503, 504} and attempt + 1 < max_attempts:
                time.sleep(0.35)
                continue
            LOGGER.warning("%s status=%s detail=%s", log_tag, exc.code, detail[:120].replace("\n", " "))
            if exc.code in {401, 403, 500, 502, 503, 504}:
                _trip_space_circuit(base)
            return None
        except Exception as exc:
            if attempt + 1 < max_attempts:
                time.sleep(0.25)
                continue
            LOGGER.warning("%s error=%s", log_tag, type(exc).__name__)
            _trip_space_circuit(base)
            return None
    return None


def analyze_document_remote(
    data: bytes,
    *,
    mime_type: str,
    doc_type: str,
    tenant: str,
    declared_profile: dict | None = None,
) -> dict | None:
    """Delegate multi-model OCR + Vision verification to certischolar-ai Space when configured."""
    base = _valid_base_url(getattr(settings, "AI_SPACE_URL", ""))
    if not base:
        return None
    boundary = "----CertiScholarBoundary7f9a2c"
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )

    add_field("mime_type", mime_type)
    add_field("doc_type", doc_type)
    add_field("tenant", tenant)
    add_field("languages", getattr(settings, "DOCUMENT_OCR_LANGUAGES", "eng+hin+pan"))
    add_field("declared_profile", json.dumps(declared_profile or {}))
    parts.append(
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"document\"\r\n"
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8")
        + data
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    return _space_post(
        base,
        "/api/ocr-verify",
        body=body,
        content_type=f"multipart/form-data; boundary={boundary}",
        timeout=28,
        log_tag="ai_space_ocr_fallback",
    )


def _to_float(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^0-9.]", "", str(val).replace(",", ""))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _norm_token(val: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(val or "").lower())


def _check_local_consistency(extracted: dict, declared: dict) -> str:
    if not extracted or not declared:
        return "NEEDS_REVIEW"
    mismatches = 0
    checks = 0
    ext_pct = _to_float(extracted.get("percentage"))
    dec_pct = _to_float(declared.get("percentage"))
    if ext_pct is not None and dec_pct is not None:
        checks += 1
        if abs(ext_pct - dec_pct) > 2.5:
            mismatches += 1
    ext_inc = _to_float(extracted.get("annualIncome"))
    dec_inc = _to_float(declared.get("annualIncome"))
    if ext_inc is not None and dec_inc is not None:
        checks += 1
        if abs(ext_inc - dec_inc) > 25000:
            mismatches += 1
    ext_reg = _norm_token(extracted.get("registrationId"))
    dec_reg = _norm_token(declared.get("regId") or declared.get("registrationId"))
    if ext_reg and dec_reg:
        checks += 1
        if ext_reg != dec_reg:
            mismatches += 1
    ext_name = _norm_token(extracted.get("fullName"))
    dec_name = _norm_token(declared.get("fullName"))
    if ext_name and dec_name:
        checks += 1
        if ext_name not in dec_name and dec_name not in ext_name:
            mismatches += 1
    if mismatches:
        return "MISMATCH_DETECTED"
    return "CONSISTENT" if checks else "NEEDS_REVIEW"


def _direct_vision_ocr(
    data: bytes,
    *,
    mime_type: str,
    doc_type: str,
    declared_profile: dict,
    fallback_fields: dict,
) -> dict | None:
    """Call Gemini or HF Vision directly from Core when certischolar-ai Space is unavailable."""
    gemini_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    prompt = (
        f"Inspect this institutional scholarship document ({doc_type}). Declared profile: {json.dumps(declared_profile)}. "
        "Read directly from the attached document image/PDF. Return strict JSON only with keys: fullName, registrationId, "
        "institution, percentage, cgpa, annualIncome, certificateNo, issuingAuthority, ifscCode, admissionProgram, "
        "validUntil, address, readabilityScore (0.0-1.0), notes (1-2 clean factual verification sentences)."
    )
    encoded = base64.b64encode(data).decode("ascii")
    if gemini_key and mime_type in {"image/png", "image/jpeg", "image/webp", "application/pdf"}:
        for model in GEMINI_DIRECT_MODELS:
            try:
                _, parsed = _post_json(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}",
                    {
                        "contents": [{"role": "user", "parts": [{"text": prompt}, {"inlineData": {"mimeType": mime_type, "data": encoded}}]}],
                        "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 420, "temperature": 0.1},
                    },
                    {},
                    timeout=12,
                )
                parts = ((parsed.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                raw = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                vision_fields = json.loads(re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip())
                notes = str(vision_fields.pop("notes", "") or "").strip()
                readability = _to_float(vision_fields.pop("readabilityScore", None))
                merged = {**fallback_fields, **{k: v for k, v in vision_fields.items() if v not in (None, "", "N/A", "null")}}
                for num_key in ("percentage", "cgpa", "annualIncome"):
                    if num_key in merged and not isinstance(merged[num_key], (int, float)):
                        conv = _to_float(merged[num_key])
                        if conv is not None:
                            merged[num_key] = int(conv) if num_key == "annualIncome" else conv
                rich_count = sum(1 for k in ("fullName", "registrationId", "percentage", "annualIncome", "institution", "certificateNo") if merged.get(k))
                conf = round(max(0.25, min(0.96, readability if readability is not None else (0.58 + 0.08 * min(4, rich_count)))), 4)
                return {
                    "pages": [{"page": 1, "engine": "gemini-vision-direct", "language": "eng", "text": notes, "confidence": conf, "lines": []}],
                    "reason": "",
                    "rawText": notes,
                    "aggregateConfidence": conf,
                    "enginesUsed": ["gemini-vision-direct"],
                    "credential": {"status": "REVIEW_REQUIRED", "reason": "VISION_DIRECT"},
                    "aiVerification": {
                        "provider": "gemini-vision-direct",
                        "model": model,
                        "extractedFields": merged,
                        "summary": notes or "Document visually inspected and structured fields verified for institutional review.",
                        "consistencyStatus": _check_local_consistency(merged, declared_profile),
                    },
                }
            except urlerror.HTTPError as exc:
                LOGGER.warning("core_direct_gemini_vision_failed model=%s status=%s", model, exc.code)
                if exc.code in {401, 403, 429}:
                    break
            except Exception as exc:
                LOGGER.warning("core_direct_gemini_vision_failed model=%s error=%s", model, type(exc).__name__)

    hf_token = (getattr(settings, "HF_API_TOKEN", "") or "").strip()
    if hf_token and mime_type in {"image/png", "image/jpeg", "image/webp"}:
        try:
            _, parsed = _post_json(
                HF_API_URL,
                {
                    "model": "Qwen/Qwen2.5-VL-7B-Instruct",
                    "messages": [
                        {"role": "system", "content": "Inspect scholarship documents. Output strict JSON only."},
                        {"role": "user", "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{encoded}"}},
                        ]},
                    ],
                    "max_tokens": 380,
                    "temperature": 0.1,
                },
                {"Authorization": f"Bearer {hf_token}"},
                timeout=12,
            )
            content = ((parsed.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            vision_fields = json.loads(re.sub(r"^```(?:json)?|```$", "", content, flags=re.M).strip())
            notes = str(vision_fields.pop("notes", "") or "").strip()
            readability = _to_float(vision_fields.pop("readabilityScore", None))
            merged = {**fallback_fields, **{k: v for k, v in vision_fields.items() if v not in (None, "", "N/A", "null")}}
            rich_count = sum(1 for k in ("fullName", "registrationId", "percentage", "annualIncome", "institution", "certificateNo") if merged.get(k))
            conf = round(max(0.25, min(0.95, readability if readability is not None else (0.55 + 0.08 * min(4, rich_count)))), 4)
            return {
                "pages": [{"page": 1, "engine": "hf-vision-direct", "language": "eng", "text": notes, "confidence": conf, "lines": []}],
                "reason": "",
                "rawText": notes,
                "aggregateConfidence": conf,
                "enginesUsed": ["hf-vision-direct"],
                "credential": {"status": "REVIEW_REQUIRED", "reason": "VISION_DIRECT"},
                "aiVerification": {
                    "provider": "huggingface-vision-direct",
                    "model": "Qwen/Qwen2.5-VL-7B-Instruct",
                    "extractedFields": merged,
                    "summary": notes or "Vision inspection extracted structured document fields.",
                    "consistencyStatus": _check_local_consistency(merged, declared_profile),
                },
            }
        except Exception as exc:
            LOGGER.warning("core_direct_hf_vision_failed error=%s", type(exc).__name__)
    return None


def _post_json(url: str, payload: dict, headers: dict[str, str], *, timeout: int = 20) -> tuple[int, dict]:
    req = urlrequest.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "CertiScholar-Core/1.0", **headers},
        method="POST",
    )
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw) if raw else {}


def local_onboarding_ocr_fallback(
    data: bytes,
    mime_type: str,
    *,
    doc_type: str = "GENERIC",
    declared_profile: dict | None = None,
) -> dict:
    """Direct Vision AI + honest structural fallback when certischolar-ai Space is offline/unconfigured."""
    text = ""
    extracted: dict[str, object] = {}
    if mime_type == "application/pdf":
        raw = data.decode("latin-1", errors="ignore")
        chunks = re.findall(r"[A-Za-z0-9.,:%/@()\- ]{6,}", raw)
        text = "\n".join(chunks[:60])[:3000]
        if match := re.search(r"\bpercentage\s*[:=]?\s*(\d{1,3}(?:\.\d{1,2})?)\s*%", text, re.I):
            extracted["percentage"] = float(match.group(1))
        if match := re.search(r"\b(?:annual income|income)\s*[:=]?\s*(\d[\d,]{2,12})", text, re.I):
            extracted["annualIncome"] = int(match.group(1).replace(",", ""))
        if match := re.search(r"\b(?:reg(?:istration)?\s*(?:id|no)|roll\s*no)\s*[:=#]?\s*([A-Z0-9/-]{5,24})", text, re.I):
            extracted["registrationId"] = match.group(1)
        if match := re.search(r"\b(?:name|applicant|student)\s*[:=]\s*([A-Za-z][A-Za-z .]{2,60})", text, re.I):
            extracted["fullName"] = match.group(1).strip().splitlines()[0]

    declared = declared_profile or {}
    if vision := _direct_vision_ocr(data, mime_type=mime_type, doc_type=doc_type, declared_profile=declared, fallback_fields=extracted):
        return vision

    if mime_type == "application/pdf":
        conf = round(min(0.86, 0.34 + 0.11 * len(extracted) + min(0.18, len(text) / 1600.0)), 4) if text else 0.28
        summary = (
            "PDF text parsed locally via Core fallback; ready for Admin verification."
            if extracted
            else "PDF has minimal selectable text and OCR Space is offline; queued for Admin inspection."
        )
    else:
        width = height = 0
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as img:
                width, height = img.size
        except Exception:
            pass
        if width and height:
            area_score = min(0.24, (min(width, 1600) * min(height, 1200)) / 3_500_000.0)
            conf = round(0.22 + area_score if width >= 300 and height >= 200 else 0.18, 4)
            summary = f"OCR Space offline; image structural check ({width}x{height}px) queued for Admin inspection."
        else:
            conf = 0.25
            summary = "OCR Space offline; image queued for Admin visual inspection."
        text = summary

    return {
        "pages": [{"page": 1, "engine": "local-fallback", "language": "eng", "text": text, "confidence": conf, "lines": []}],
        "reason": "",
        "rawText": text,
        "aggregateConfidence": conf,
        "enginesUsed": ["local-fallback"],
        "credential": {"status": "REVIEW_REQUIRED", "reason": "REMOTE_SPACE_OFFLINE" if mime_type == "application/pdf" else "IMAGE_NEEDS_SOURCE_CHECK"},
        "imageVerification": {
            "status": "NEEDS_REVIEW" if mime_type != "application/pdf" else "TEXT_ONLY",
            "imagesInspected": 1 if mime_type != "application/pdf" else 0,
            "visualIntegrity": "UNVERIFIED",
            "alerts": [],
            "summary": summary,
        },
        "aiVerification": {
            "provider": "local-fallback",
            "model": "structural-v2",
            "extractedFields": extracted,
            "summary": summary,
            "consistencyStatus": _check_local_consistency(extracted, declared),
        },
    }


def score_risk(payload: dict) -> dict:
    """Call certischolar-ai /api/risk-score, or fall back to calibrated dynamic scoring."""
    base = _valid_base_url(getattr(settings, "AI_SPACE_URL", ""))
    if base:
        if remote := _space_post(
            base,
            "/api/risk-score",
            body=json.dumps(payload).encode("utf-8"),
            content_type="application/json",
            timeout=10,
            log_tag="ai_space_risk_fallback",
        ):
            return remote

    conf = float(payload.get("ocr_confidence") if payload.get("ocr_confidence") is not None else 0.9)
    signed = bool(payload.get("has_digital_signature"))
    pct_c = payload.get("claimed_percentage")
    pct_o = payload.get("ocr_percentage")
    inc_c = payload.get("claimed_income")
    inc_o = payload.get("ocr_income")
    velocity = int(payload.get("submission_velocity_24h") or 0)
    prior_rej = int(payload.get("prior_rejections") or 0)
    prof_delta = float(payload.get("onboarding_profile_delta") or 0.0)
    age_hours = float(payload.get("account_age_hours") if payload.get("account_age_hours") is not None else 720.0)

    has_ocr_numbers = pct_o is not None or inc_o is not None
    # Distinguish pure OCR unavailability (no extracted fields and no fraud flags) from suspicious mismatch.
    pure_unextracted = (
        not has_ocr_numbers
        and not payload.get("duplicate_checksum")
        and not payload.get("doc_type_mismatch")
        and prof_delta < 0.4
        and prior_rej == 0
        and velocity < 3
    )

    factors = []
    if pure_unextracted:
        score = 18 if age_hours < 24 and not signed else 14
        factors.append({"code": "OCR_PENDING_REVIEW", "label": "Automated OCR incomplete; queued for manual Admin review", "impact": "LOW"})
        if age_hours < 24 and not signed:
            factors.append({"code": "NEW_ACCOUNT_UNSIGNED", "label": "Newly registered account with unsigned proof", "impact": "LOW"})
    else:
        score = 3 if signed and conf >= 0.85 else max(4, round((1.0 - min(0.95, conf)) * 32))
        if pct_c is not None and pct_o is not None and abs(float(pct_c) - float(pct_o)) > 2.5:
            score += 34
            factors.append({"code": "PERCENTAGE_MISMATCH", "label": "Claimed percentage differs from OCR value", "impact": "HIGH"})
        if inc_c is not None and inc_o is not None and abs(float(inc_c) - float(inc_o)) > max(25000, float(inc_c) * 0.25):
            score += 30
            factors.append({"code": "INCOME_DELTA", "label": "Declared income differs significantly from OCR income", "impact": "HIGH"})
        if payload.get("duplicate_checksum"):
            score += 42
            factors.append({"code": "DUPLICATE_DOCUMENT_SHA", "label": "Duplicate checksum found across accounts", "impact": "CRITICAL"})
        if payload.get("doc_type_mismatch"):
            score += 24
            factors.append({"code": "DOCUMENT_TYPE_MISMATCH", "label": "Document classification mismatch", "impact": "HIGH"})
        if prof_delta >= 0.4:
            score += 14
            factors.append({"code": "ONBOARDING_PROFILE_DELTA", "label": "Declared onboarding details diverge from ID document", "impact": "MEDIUM"})
        if velocity >= 3:
            score += 14
            factors.append({"code": "HIGH_SUBMISSION_VELOCITY", "label": f"{velocity} submissions within 24 hours", "impact": "MEDIUM"})
        if prior_rej >= 1:
            score += min(24, 12 * prior_rej)
            factors.append({"code": "PRIOR_REJECTIONS", "label": f"{prior_rej} prior verification rejection(s)", "impact": "MEDIUM"})
        if conf < 0.72:
            score += max(10, round((0.75 - conf) * 35))
            factors.append({"code": "LOW_OCR_CONFIDENCE", "label": f"Low OCR confidence ({conf:.2f})", "impact": "MEDIUM"})
        if age_hours < 24 and not signed:
            score += 6
            factors.append({"code": "NEW_ACCOUNT_UNSIGNED", "label": "Newly registered account with unsigned proof", "impact": "LOW"})
        if not factors:
            factors.append({"code": "CLEAN_PROFILE_MATCH", "label": "Declared fields align cleanly with evidence", "impact": "LOW"})

    score = max(0, min(100, int(score)))
    level = "CRITICAL" if score >= 80 else "HIGH" if score >= 55 else "MEDIUM" if score >= 30 else "LOW"
    return {"riskScore": score, "riskLevel": level, "modelVersion": "deterministic-fallback-v2", "riskFactors": factors}


RICH_LIST_TASKS = {
    "profile_suggestions",
    "application_tips",
    "scheme_eligibility",
    "scheme_audience",
}


def _clean_ai_text(raw: str, *, strip_markdown: bool = False) -> str:
    text = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S).strip()
    text = text.replace("\u2014", ": ").replace("\u2013", "-").strip()
    if strip_markdown:
        lines = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            has_heading_frame = bool(re.match(r"^\s*(?:#{1,6}\s+|\*\*.*\*\*\s*$|__.*__\s*$)", s))
            plain_line = re.sub(r"[*_`#]+", "", s).strip()
            if (has_heading_frame or plain_line.endswith(":")) and re.fullmatch(
                r"(?:[A-Za-z0-9 &/'-]{1,40}(?:Profile|Bio|Summary|Overview|Program)|(?:Bio|Profile|Summary|Overview|Program|Title|Subject)\s*:)",
                plain_line,
                re.I,
            ):
                continue
            if re.match(r"^(?:Program|Profile|Subject|Title)\s*:\s*[^.]{0,80}$", plain_line, re.I):
                continue
            s = re.sub(r"^\s*#{1,6}\s+", "", s)
            s = re.sub(r"^\*{1,2}(?:Bio|Summary|Profile|Program|Overview|Draft)\s*:?\*{0,2}\s*", "", s, flags=re.I)
            s = re.sub(r"\*\*(.*?)\*\*", r"\1", s)
            s = re.sub(r"__(.*?)__", r"\1", s)
            s = re.sub(r"`([^`]+)`", r"\1", s)
            if s.strip():
                lines.append(s.strip())
        text = "\n\n".join(lines).strip()
    return text


def draft_text_with_ai(task: str, context: dict | None = None) -> dict:
    """Draft institutional text via certischolar-ai Space -> Groq -> Gemini -> HF Router -> deterministic templates."""
    ctx = context or {}
    strip_md = task not in RICH_LIST_TASKS
    base = _valid_base_url(getattr(settings, "AI_SPACE_URL", ""))
    if base:
        parsed = _space_post(
            base,
            "/api/ai/assist",
            body=json.dumps({"task": task, "context": ctx}).encode("utf-8"),
            content_type="application/json",
            timeout=14,
            log_tag="ai_space_assist_fallback",
        )
        if isinstance(parsed, dict) and parsed.get("text"):
            parsed["text"] = _clean_ai_text(parsed["text"], strip_markdown=strip_md)
            if parsed["text"]:
                return parsed

    groq_key = (getattr(settings, "GROQ_API_KEY", "") or "").strip()
    title = str(ctx.get("schemeTitle") or ctx.get("title") or "CertiScholar Program")
    name = str(ctx.get("name") or ctx.get("fullName") or "Participant")
    notes = str(ctx.get("notes") or ctx.get("context") or "")
    doc_label = str(ctx.get("documentLabel") or ctx.get("docLabel") or "")
    doc_extra = f" Document: {doc_label}." if doc_label else ""
    format_rule = (
        "You may use **bold** emphasis and concise bullet items where helpful."
        if not strip_md
        else "Return ONLY the body sentences as plain text. Do NOT include any title, markdown (**bold**, #, backticks), or labels like Bio: or Program:."
    )
    sys_prompt = f"Write formal, clear scholarship portal copy. Never use emojis, em-dashes, or <think> tags. {format_rule}"
    usr_prompt = f"Task: {task}. Subject: {name}. Program: {title}.{doc_extra} Details: {notes}"

    if groq_key:
        for model in ("qwen/qwen3.8-27b", "openai/gpt-oss-20b"):
            try:
                req = urlrequest.Request(
                    "https://api.groq.com/openai/v1/chat/completions",
                    data=json.dumps({
                        "model": model,
                        "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": usr_prompt}],
                        "max_tokens": 320,
                        "temperature": 0.4,
                    }).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {groq_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "CertiScholar-Core/1.0",
                    },
                    method="POST",
                )
                with urlrequest.urlopen(req, timeout=25) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                    content = ((parsed.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    text = _clean_ai_text(content, strip_markdown=strip_md)
                    if text:
                        return {"text": text, "provider": "groq", "model": model, "task": task}
            except Exception as exc:
                LOGGER.warning("direct_groq_assist_fallback model=%s error=%s", model, type(exc).__name__)

    gemini_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if gemini_key:
        for model in GEMINI_DIRECT_MODELS:
            try:
                req = urlrequest.Request(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}",
                    data=json.dumps({
                        "systemInstruction": {"parts": [{"text": sys_prompt}]},
                        "contents": [{"role": "user", "parts": [{"text": usr_prompt}]}],
                        "generationConfig": {"maxOutputTokens": 480, "temperature": 0.4},
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "CertiScholar-Core/1.0"},
                    method="POST",
                )
                with urlrequest.urlopen(req, timeout=12) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                    parts = ((parsed.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                    text = _clean_ai_text(" ".join(p.get("text", "") for p in parts if isinstance(p, dict)), strip_markdown=strip_md)
                    if text:
                        return {"text": text, "provider": "gemini", "model": model, "task": task}
            except urlerror.HTTPError as exc:
                LOGGER.warning("direct_gemini_assist_fallback model=%s status=%s", model, exc.code)
                if exc.code in {401, 403, 429}:
                    break
            except Exception as exc:
                LOGGER.warning("direct_gemini_assist_fallback model=%s error=%s", model, type(exc).__name__)

    token = (getattr(settings, "HF_API_TOKEN", "") or "").strip()
    if token:
        body = {
            "model": "Qwen/Qwen2.5-72B-Instruct",
            "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": usr_prompt}],
            "max_tokens": 220,
            "temperature": 0.45,
        }
        try:
            req = urlrequest.Request(
                HF_API_URL,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "User-Agent": "CertiScholar-Core/1.0",
                },
                method="POST",
            )
            with urlrequest.urlopen(req, timeout=25) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
                content = ((parsed.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                text = _clean_ai_text(content, strip_markdown=strip_md)
                if text:
                    return {"text": text, "provider": "huggingface-router", "model": body["model"], "task": task}
        except Exception as exc:
            LOGGER.warning("direct_hf_assist_fallback error=%s", type(exc).__name__)

    fallback = DEFAULT_DRAFT_TEMPLATES.get(task, "Draft prepared for institutional review.")
    if title := (ctx.get("schemeTitle") or ctx.get("title")):
        fallback = f"{fallback} ({title})"
    return {"text": _clean_ai_text(fallback, strip_markdown=strip_md), "provider": "deterministic-template", "model": "certischolar-template-v1", "task": task}
