"""Durable OCR queue and fenced publication of results."""

import json
import logging
import os
import re
import signal
import subprocess
import sys
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from certischolar.api import APIError

from .models import Application, ApplicationStatus, Document, DocumentOCR, DocumentType, ExtractedField, WorkflowEvent
from .profile_rules import extraction_patterns
from .storage import read_document
from .workflow import REVIEW_STATES, latest_document

LOGGER = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
PROCESS_TIMEOUT = 80
SIGNATURE_TIMEOUT = 20
LEASE_DURATION = timedelta(seconds=150)
MARKSHEET_FIELDS = {
    "percentage": r"\bpercentage\s*[:=]?\s*(\d{1,3}(?:\.\d{1,2})?)\s*%",
    "marks_obtained": r"\b(?:total marks obtained|marks obtained)\s*[:=]?\s*(\d{1,5}(?:\.\d{1,2})?)\b",
    "max_marks": r"\b(?:maximum marks|max marks)\s*[:=]?\s*(\d{1,5}(?:\.\d{1,2})?)\b",
}
DOCUMENT_FIELDS = {
    DocumentType.MARKSHEET_10TH: MARKSHEET_FIELDS,
    DocumentType.MARKSHEET_12TH: MARKSHEET_FIELDS,
    DocumentType.INCOME_CERTIFICATE: {
        "annual_income": r"\bannual (?:family )?income\s*[:=]?\s*(?:INR|Rs\.?|₹)?\s*(\d[\d,]{0,12})(?![\d,.])",
    },
    DocumentType.ADMISSION_LETTER: {
        "roll_number": r"\b(?:reg(?:istration)?|roll|application)\s*(?:id|no|number)\s*[:=#]?\s*([A-Z0-9/-]{4,24})",
    },
    DocumentType.BONAFIDE_CERTIFICATE: {
        "roll_number": r"\b(?:reg(?:istration)?|roll)\s*(?:id|no|number)\s*[:=#]?\s*([A-Z0-9/-]{4,24})",
    },
    DocumentType.BANK_PASSBOOK: {
        "ifsc_code": r"\bIFSC\s*[:=#]?\s*([A-Z]{4}0[A-Z0-9]{6})\b",
    },
    DocumentType.RECOMMENDATION_LETTER: {
        "reference_number": r"\b(?:ref(?:erence)?)\s*(?:no|id|#)?\s*[:=#]?\s*([A-Z0-9/-]{4,24})",
    },
    DocumentType.OTHER_DOCUMENT: {
        "reference_number": r"\b(?:ref(?:erence)?|cert(?:ificate)?)\s*(?:no|id|#)?\s*[:=#]?\s*([A-Z0-9/-]{4,24})",
    },
}
CLASSIFICATION_MARKERS = {
    DocumentType.MARKSHEET_10TH: r"\b(?:class\s+(?:x|10)(?![i\d])|secondary school examination)\b",
    DocumentType.MARKSHEET_12TH: r"\b(?:class\s+(?:xii|12)|senior secondary)\b",
    DocumentType.INCOME_CERTIFICATE: r"\b(?:income certificate|annual (?:family )?income)\b",
    DocumentType.CASTE_CERTIFICATE: r"\b(?:caste certificate|category certificate)\b",
    DocumentType.RESIDENCE_PROOF: r"\b(?:residence certificate|domicile certificate)\b",
    DocumentType.DISABILITY_CERTIFICATE: r"\bdisability certificate\b",
    DocumentType.ADMISSION_LETTER: r"\b(?:admission letter|provisional admission|offer of admission)\b",
    DocumentType.BONAFIDE_CERTIFICATE: r"\b(?:bonafide student|bonafide certificate|bona fide)\b",
    DocumentType.BANK_PASSBOOK: r"\b(?:passbook|ifsc|account holder|bank statement)\b",
    DocumentType.RECOMMENDATION_LETTER: r"\b(?:letter of recommendation|recommendation letter|to whom it may concern)\b",
}


def classify_pages(pages, declared_type):
    if declared_type == DocumentType.OTHER_DOCUMENT:
        return {"status": "UNCLASSIFIED", "candidates": [], "classifier": "document-markers-v1"}
    text = "\n".join(page["text"] for page in pages)
    candidates = []
    # A senior secondary title includes the shorter secondary phrase.
    if re.search(CLASSIFICATION_MARKERS[DocumentType.MARKSHEET_12TH], text, re.IGNORECASE):
        text = re.sub(r"\bsenior secondary school examination\b", "senior secondary", text, flags=re.IGNORECASE)
    for kind, pattern in CLASSIFICATION_MARKERS.items():
        if re.search(pattern, text, re.IGNORECASE):
            candidates.append(kind)
    if len(candidates) > 1:
        state = "AMBIGUOUS"
    elif not candidates:
        state = "UNCLASSIFIED"
    elif candidates[0] == declared_type:
        state = "COMPATIBLE"
    else:
        state = "TYPE_MISMATCH"
    return {"status": state, "candidates": candidates, "classifier": "document-markers-v1"}


@transaction.atomic
def claim():
    now = timezone.now()
    pending = Q(state=DocumentOCR.State.QUEUED, available_at__lte=now)
    expired = Q(state=DocumentOCR.State.PROCESSING, lease_expires_at__lte=now)
    jobs = DocumentOCR.objects.select_for_update(skip_locked=True)
    jobs.filter(expired, attempts__gte=MAX_ATTEMPTS).update(
        state=DocumentOCR.State.FAILED, reason="ATTEMPTS_EXHAUSTED", finished_at=now,
        lease=None, lease_expires_at=None,
    )
    job = jobs.filter(pending | expired, attempts__lt=MAX_ATTEMPTS).order_by("available_at", "pk").first()
    if job is not None:
        job.state = DocumentOCR.State.PROCESSING
        job.lease = uuid.uuid4()
        job.lease_expires_at = now + LEASE_DURATION
        job.attempts += 1
        job.save(update_fields=["state", "lease", "lease_expires_at", "attempts"])
    return job


def extract(document):
    data = read_document(document)
    if getattr(settings, "AI_SPACE_URL", ""):
        from services.ai_client import analyze_document_remote

        applicant = document.application.applicant
        scheme_docs = document.application.scheme.required_documents if isinstance(document.application.scheme.required_documents, list) else []
        req_match = next(
            (d for d in scheme_docs if d.get("docType") == document.doc_type and (
                not document.custom_label or (d.get("label") or "").strip().lower() == document.custom_label.strip().lower()
            )),
            None,
        )
        declared = {
            "fullName": applicant.full_name,
            "regId": applicant.reg_id or "",
            "percentage": float(document.application.declared_percentage)
            if document.application.declared_percentage is not None
            else None,
            "annualIncome": document.application.declared_annual_income,
            "customLabel": document.custom_label or (req_match.get("label") if req_match else ""),
            "requirementReason": (req_match.get("reason") if req_match else ""),
        }
        remote = analyze_document_remote(
            data,
            mime_type=document.mime_type,
            doc_type=document.doc_type,
            tenant=applicant.tenant_id,
            declared_profile=declared,
        )
        if remote and isinstance(remote.get("pages"), list):
            return {
                "pages": remote["pages"],
                "reason": remote.get("reason", ""),
                "credential": remote.get("credential"),
                "imageVerification": remote.get("imageVerification"),
            }
    args = [
        "-m", "services.ocr.engine", document.mime_type,
        "--languages", settings.DOCUMENT_OCR_LANGUAGES,
    ]
    if settings.DOCUMENT_OCR_MODEL_DIR:
        args.extend(["--model-dir", settings.DOCUMENT_OCR_MODEL_DIR])
    result = run_document_process(args, data, timeout=PROCESS_TIMEOUT)
    result["credential"] = check_credential(document, data)
    return result


def check_credential(document, data):
    if document.mime_type != "application/pdf":
        return {"status": "REVIEW_REQUIRED", "reason": "IMAGE_NEEDS_SOURCE_CHECK"}
    args = [
        "-m", "services.ocr.credential",
        "--tenant", document.application.applicant.tenant_id,
        "--document-type", document.doc_type,
    ]
    if settings.DOCUMENT_CREDENTIAL_TRUST_CONFIG:
        args.extend(["--trust-config", settings.DOCUMENT_CREDENTIAL_TRUST_CONFIG])
    try:
        return run_document_process(args, data, timeout=SIGNATURE_TIMEOUT)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        LOGGER.warning("document_credential_check_unavailable document_id=%s error_type=%s",
                       document.pk, type(error).__name__)
        return {"status": "REVIEW_REQUIRED", "reason": "SIGNATURE_CHECK_UNAVAILABLE"}


def run_document_process(args, data, *, timeout):
    # The PDF/image parser receives no database, storage, or gateway credentials.
    child_environment = {
        key: os.environ[key] for key in (
            "PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "LD_LIBRARY_PATH",
            "TESSDATA_PREFIX",
        ) if key in os.environ
    }
    child_environment.update(OMP_THREAD_LIMIT="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", PYTHONUTF8="1")
    with subprocess.Popen(
        [sys.executable, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd=settings.BASE_DIR, env=child_environment, start_new_session=os.name == "posix",
    ) as parser:
        try:
            output, _ = parser.communicate(input=data, timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                try:
                    os.killpg(parser.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                parser.kill()
            parser.communicate()
            raise
        if parser.returncode:
            raise subprocess.CalledProcessError(parser.returncode, args)
    return json.loads(output)


def record_suggestions(document, pages, profile=None):
    patterns = extraction_patterns(profile["definition"]) if profile else DOCUMENT_FIELDS.get(document.doc_type, {})
    for name, pattern in patterns.items():
        candidates = {}
        for page in pages:
            baseline = {"text": page["text"], "box": None, "confidence": 0}
            for line in page["lines"] or [baseline]:
                for match in re.finditer(pattern, line["text"], re.IGNORECASE):
                    value = match[1].replace(",", "")
                    old = candidates.get(value)
                    if old is None or line["confidence"] > old[1]["confidence"]:
                        candidates[value] = (page["page"], line)
        if len(candidates) != 1:
            continue
        value, (number, line) = next(iter(candidates.items()))
        x1, y1, x2, y2 = line["box"] or (None, None, None, None)
        ExtractedField.objects.get_or_create(
            document=document, field_name=name,
            defaults={
                "extracted_value": value, "page_number": number, "confidence": line["confidence"],
                "box_xmin": x1, "box_ymin": y1, "box_xmax": x2, "box_ymax": y2,
            },
        )


@transaction.atomic
def finish(job, *, result=None, failure=""):
    document = Document.objects.filter(pk=job.pk).first()
    if document is None:
        return
    application = Application.objects.select_for_update().filter(pk=document.application_id).first()
    if application is None:
        return
    current = DocumentOCR.objects.select_for_update().filter(
        pk=job.pk, state=DocumentOCR.State.PROCESSING, lease=job.lease,
    ).first()
    if current is None:
        return
    now = timezone.now()
    latest = latest_document(application, document.doc_type, document.custom_label)
    current.lease = current.lease_expires_at = None
    active = application.status in REVIEW_STATES | {ApplicationStatus.DRAFT}
    if not active or latest is None or latest.pk != document.pk:
        current.state, current.reason = DocumentOCR.State.SUPERSEDED, "VERSION_OR_CASE_CLOSED"
    elif failure and current.attempts < MAX_ATTEMPTS:
        current.state, current.reason = DocumentOCR.State.QUEUED, failure
        current.available_at = now + timedelta(seconds=15 * current.attempts)
        current.save(update_fields=["state", "reason", "available_at", "lease", "lease_expires_at"])
        return
    elif failure:
        current.state, current.reason = DocumentOCR.State.FAILED, failure
    else:
        current.pages = result["pages"]
        current.classification = classify_pages(current.pages, document.doc_type)
        current.reason = result["reason"]
        img_ver = result.get("imageVerification")
        if isinstance(img_ver, dict) and img_ver.get("status") == "SUSPICIOUS" and not current.reason:
            current.reason = "IMAGE_INTEGRITY_ALERT"
        if not current.reason and current.classification["status"] in {"AMBIGUOUS", "TYPE_MISMATCH"}:
            current.reason = "DOCUMENT_TYPE_REVIEW"
        current.state = DocumentOCR.State.REVIEW_REQUIRED if current.reason else DocumentOCR.State.SUCCEEDED
        document.raw_ocr_text = "\n\n".join(page["text"] for page in current.pages)
        scores = [page["confidence"] for page in current.pages if page["confidence"] is not None]
        document.aggregate_confidence = round(sum(scores) / len(scores), 4) if scores else 0
        if current.state == DocumentOCR.State.SUCCEEDED and document.status == Document.DocStatus.UPLOADED:
            document.status = Document.DocStatus.OCR_DONE
        document.save(update_fields=["status", "raw_ocr_text", "aggregate_confidence"])
        if current.classification["status"] not in {"AMBIGUOUS", "TYPE_MISMATCH"}:
            record_suggestions(document, current.pages, current.profile_snapshot)
        if credential := result.get("credential"):
            current.credential_check = {
                **credential,
                "method": "PDF_SIGNATURE",
                "documentSha256": document.sha256_checksum,
                "checkedAt": now.isoformat(),
                **({"imageVerification": img_ver} if isinstance(img_ver, dict) else {}),
            }
            WorkflowEvent.objects.create(
                application=application, event="document.credential_signature_checked", request_id=job.request_id,
                details={"document_id": str(document.pk), "status": credential["status"],
                         "reason": credential["reason"], "issuer": credential.get("issuer")},
            )
        elif isinstance(img_ver, dict):
            existing = current.credential_check or {}
            current.credential_check = {
                "status": existing.get("status", "REVIEW_REQUIRED"),
                "reason": existing.get("reason", img_ver.get("status", "IMAGE_CHECK")),
                **existing,
                "imageVerification": img_ver,
            }
        application.save(update_fields=["updated_at"])
    current.finished_at = now
    current.save(update_fields=["state", "reason", "pages", "credential_check", "classification", "finished_at",
                                "lease", "lease_expires_at"])
    WorkflowEvent.objects.create(
        application=application, event="document.ocr_finished", request_id=job.request_id,
        details={"document_id": str(document.pk), "status": current.state, "reason": current.reason},
    )


def process_one():
    job = claim()
    if job is None:
        return False
    try:
        result = extract(job.document)
    except Document.DoesNotExist:
        return True
    except (APIError, OSError, subprocess.SubprocessError, ValueError) as error:
        LOGGER.warning("document_ocr_retry document_id=%s error_type=%s", job.pk, type(error).__name__)
        finish(job, failure="OCR_TIMEOUT" if isinstance(error, subprocess.TimeoutExpired) else "OCR_UNAVAILABLE")
    else:
        finish(job, result=result)
    return True
