"""HTTPS integration client for certischolar-ai Space with deterministic & HF fallback."""

from __future__ import annotations

import json
import logging
import re
from urllib import error as urlerror
from urllib import request as urlrequest

from django.conf import settings

LOGGER = logging.getLogger(__name__)
HF_API_URL = "https://router.huggingface.co/v1/chat/completions"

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


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "CertiScholar-Core/1.0"}
    if secret := getattr(settings, "AI_SERVICE_SECRET", ""):
        headers["X-AI-Service-Secret"] = secret
    base = getattr(settings, "AI_SPACE_URL", "")
    if ".hf.space" in base and (hf_token := getattr(settings, "HF_API_TOKEN", "")):
        headers["Authorization"] = f"Bearer {hf_token}"
    return headers


def _valid_base_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    return url if url.startswith(("http://", "https://")) else ""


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
    try:
        req = urlrequest.Request(
            f"{base}/api/ocr-verify",
            data=body,
            headers={**_headers(), "Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urlrequest.urlopen(req, timeout=35) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        LOGGER.warning("ai_space_ocr_fallback error=%s", type(exc).__name__)
        return None


def local_onboarding_ocr_fallback(data: bytes, mime_type: str) -> dict:
    """Fast local extraction fallback when certischolar-ai Space URL is offline/unconfigured."""
    text = ""
    if mime_type == "application/pdf":
        raw = data.decode("latin-1", errors="ignore")
        chunks = re.findall(r"[A-Za-z0-9.,:%/@()\- ]{6,}", raw)
        text = "\n".join(chunks[:60])[:3000]
    else:
        text = "Image document uploaded for manual & AI verification."
    extracted = {}
    if match := re.search(r"\bpercentage\s*[:=]?\s*(\d{1,3}(?:\.\d{1,2})?)\s*%", text, re.I):
        extracted["percentage"] = float(match.group(1))
    if match := re.search(r"\b(?:annual income|income)\s*[:=]?\s*(\d[\d,]{2,12})", text, re.I):
        extracted["annualIncome"] = int(match.group(1).replace(",", ""))
    if match := re.search(r"\b(?:reg(?:istration)?\s*(?:id|no)|roll\s*no)\s*[:=#]?\s*([A-Z0-9/-]{5,24})", text, re.I):
        extracted["registrationId"] = match.group(1)
    return {
        "pages": [{"page": 1, "engine": "local-fallback", "language": "eng", "text": text, "confidence": 0.78, "lines": []}],
        "reason": "",
        "rawText": text,
        "aggregateConfidence": 0.78 if text else 0.4,
        "enginesUsed": ["local-fallback"],
        "credential": {"status": "REVIEW_REQUIRED", "reason": "REMOTE_SPACE_OFFLINE" if mime_type == "application/pdf" else "IMAGE_NEEDS_SOURCE_CHECK"},
        "aiVerification": {
            "provider": "local-fallback",
            "model": "regex-v1",
            "extractedFields": extracted,
            "summary": "Document metadata parsed locally; ready for Admin visual inspection.",
            "consistencyStatus": "NEEDS_REVIEW",
        },
    }


def score_risk(payload: dict) -> dict:
    """Call certischolar-ai /api/risk-score, or fall back to calibrated deterministic scoring."""
    base = _valid_base_url(getattr(settings, "AI_SPACE_URL", ""))
    if base:
        try:
            req = urlrequest.Request(
                f"{base}/api/risk-score",
                data=json.dumps(payload).encode("utf-8"),
                headers={**_headers(), "Content-Type": "application/json"},
                method="POST",
            )
            with urlrequest.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            LOGGER.warning("ai_space_risk_fallback error=%s", type(exc).__name__)

    score = 8
    factors = []
    pct_c = payload.get("claimed_percentage")
    pct_o = payload.get("ocr_percentage")
    if pct_c is not None and pct_o is not None and abs(float(pct_c) - float(pct_o)) > 2.5:
        score += 34
        factors.append({"code": "PERCENTAGE_MISMATCH", "label": "Claimed percentage differs from OCR value", "impact": "HIGH"})
    inc_c = payload.get("claimed_income")
    inc_o = payload.get("ocr_income")
    if inc_c is not None and inc_o is not None and abs(float(inc_c) - float(inc_o)) > max(25000, float(inc_c) * 0.25):
        score += 30
        factors.append({"code": "INCOME_DELTA", "label": "Declared income differs significantly from OCR income", "impact": "HIGH"})
    if payload.get("duplicate_checksum"):
        score += 42
        factors.append({"code": "DUPLICATE_DOCUMENT_SHA", "label": "Duplicate checksum found across accounts", "impact": "CRITICAL"})
    if payload.get("doc_type_mismatch"):
        score += 24
        factors.append({"code": "DOCUMENT_TYPE_MISMATCH", "label": "Document classification mismatch", "impact": "HIGH"})
    conf = float(payload.get("ocr_confidence") if payload.get("ocr_confidence") is not None else 0.9)
    if conf < 0.72:
        score += 18
        factors.append({"code": "LOW_OCR_CONFIDENCE", "label": f"Low OCR confidence ({conf:.2f})", "impact": "MEDIUM"})
    score = max(0, min(100, score))
    level = "CRITICAL" if score >= 80 else "HIGH" if score >= 55 else "MEDIUM" if score >= 30 else "LOW"
    if not factors:
        factors.append({"code": "CLEAN_PROFILE_MATCH", "label": "Declared fields align cleanly with evidence", "impact": "LOW"})
    return {"riskScore": score, "riskLevel": level, "modelVersion": "deterministic-fallback-v1", "riskFactors": factors}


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
            plain_line = re.sub(r"[*_`#]+", "", s).strip()
            if re.fullmatch(r"(?:[A-Za-z0-9 &/'-]{1,40}(?:Profile|Bio|Summary|Overview|Program|Bio:|Program:|Title:))", plain_line, re.I):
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
        try:
            req = urlrequest.Request(
                f"{base}/api/ai/assist",
                data=json.dumps({"task": task, "context": ctx}).encode("utf-8"),
                headers={**_headers(), "Content-Type": "application/json"},
                method="POST",
            )
            with urlrequest.urlopen(req, timeout=25) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
                if isinstance(parsed, dict) and parsed.get("text"):
                    parsed["text"] = _clean_ai_text(parsed["text"], strip_markdown=strip_md)
                    if parsed["text"]:
                        return parsed
        except Exception as exc:
            LOGGER.warning("ai_space_assist_fallback error=%s", type(exc).__name__)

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
        for model in ("gemini-3-flash-preview", "gemini-flash-latest"):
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
                with urlrequest.urlopen(req, timeout=25) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                    parts = ((parsed.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                    text = _clean_ai_text(" ".join(p.get("text", "") for p in parts if isinstance(p, dict)), strip_markdown=strip_md)
                    if text:
                        return {"text": text, "provider": "gemini", "model": model, "task": task}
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
