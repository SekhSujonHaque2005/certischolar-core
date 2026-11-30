"""Verify signatures on original credential PDFs using locally approved issuer data."""

import argparse
import hashlib
import io
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from asn1crypto import crl, pem
from pyhanko.keys import load_certs_from_pemder
from pyhanko.pdf_utils.misc import PdfReadError
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign.validation import validate_pdf_signature
from pyhanko.sign.validation.status import SignatureCoverageLevel
from pyhanko_certvalidator import ValidationContext

MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_PDF_SIGNATURES = 8


def review(reason):
    return {"status": "REVIEW_REQUIRED", "reason": reason}


def load_trust(config_path, now):
    config = json.loads(config_path.read_text(encoding="utf-8"))
    directory = config_path.parent
    roots = list(load_certs_from_pemder(directory / filename for filename in config["roots"]))
    pins = config["issuers"]
    if not roots or not isinstance(pins, dict):
        raise ValueError("Missing root certificates or issuer rules.")
    for fingerprint, rule in pins.items():
        if (
            not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            or not isinstance(rule["issuer"], str) or not rule["issuer"] or len(rule["issuer"]) > 80
            or any(not isinstance(rule[key], list) or not rule[key]
                   or not all(isinstance(value, str) and value for value in rule[key])
                   for key in ("tenants", "documentTypes"))
        ):
            raise ValueError("Invalid issuer rule.")
    for root in roots:
        if hashlib.sha256(root.dump()).hexdigest() in pins:
            raise ValueError("An issuer pin must refer to an end-entity signing certificate.")

    lists = []
    for filename in config["crls"]:
        content = (directory / filename).read_bytes()
        if pem.detect(content):
            _, _, content = pem.unarmor(content)
        entry = crl.CertificateList.load(content)
        dates = entry["tbs_cert_list"]
        start, end = dates["this_update"].native, dates["next_update"].native
        if end is not None and start <= now < end:
            lists.append(entry)
    return roots, pins, lists


def check(data, config_path, tenant, document_type, *, now=None):
    now = now or datetime.now(timezone.utc)
    try:
        pdf = PdfFileReader(io.BytesIO(data), strict=True)
        if pdf.encrypted:
            return review("ENCRYPTED_PDF")
        signatures = pdf.embedded_regular_signatures
    except (PdfReadError, ValueError, TypeError, KeyError, IndexError):
        return review("UNREADABLE_PDF")
    if not signatures:
        return review("NO_PDF_SIGNATURE")
    if len(signatures) > MAX_PDF_SIGNATURES:
        return review("TOO_MANY_SIGNATURES")
    if config_path is None:
        return review("ISSUER_TRUST_NOT_CONFIGURED")

    roots, pins, lists = load_trust(config_path, now)
    reason = "ISSUER_NOT_APPROVED"
    for signature in signatures:
        certificate = signature.signer_cert
        fingerprint = hashlib.sha256(certificate.dump()).hexdigest()
        profile = pins.get(fingerprint)
        if (not profile or certificate.ca or tenant not in profile["tenants"]
                or document_type not in profile["documentTypes"]):
            continue
        if not lists:
            return review("REVOCATION_DATA_UNAVAILABLE")
        # Accept only approved trust anchors and signed revocation data supplied by
        # operations. URLs inside the document and certificate chain are never fetched.
        context = ValidationContext(
            trust_roots=roots, moment=now, crls=lists, allow_fetching=False, revocation_mode="require",
            time_tolerance=timedelta(0),
        )
        status = validate_pdf_signature(signature, signer_validation_context=context)
        if not status.intact or not status.valid:
            reason = "SIGNATURE_INVALID"
        elif status.coverage != SignatureCoverageLevel.ENTIRE_FILE:
            reason = "FILE_NOT_FULLY_SIGNED"
        elif not status.bottom_line:
            reason = "SIGNER_STATUS_UNCONFIRMED"
        else:
            expiry = min(
                *(entry["tbs_cert_list"]["next_update"].native for entry in lists),
                *(cert["tbs_certificate"]["validity"]["not_after"].native
                  for cert in status.validation_path.iter_certs(include_root=True)),
            )
            return {
                "status": "SIGNATURE_VALID", "reason": "",
                "issuer": profile["issuer"], "signerFingerprint": fingerprint, "validUntil": expiry.isoformat(),
            }
    return review(reason)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--document-type", required=True)
    parser.add_argument("--trust-config", type=Path)
    args = parser.parse_args()
    data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if not data or len(data) > MAX_INPUT_BYTES:
        parser.error("Document input size is invalid.")
    print(json.dumps(check(data, args.trust_config, args.tenant, args.document_type), allow_nan=False))


if __name__ == "__main__":
    main()
