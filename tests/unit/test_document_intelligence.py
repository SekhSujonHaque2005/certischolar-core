import io
import json
import shutil
from datetime import datetime, timedelta, timezone as utc
from pathlib import Path

import pytest
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from apps.documents import ocr_jobs
from apps.documents.models import Application, ApplicationStatus, Document, DocumentOCR, DocumentSourceCheck
from apps.identity.authentication import encode_hs256_jwt
from apps.identity.models import Role, User
from apps.schemes.models import ScholarshipScheme


JWT_SECRET = "document-intelligence-test"


def bearer(user):
    return {"HTTP_AUTHORIZATION": f"Bearer {encode_hs256_jwt(user, JWT_SECRET, acr=user.last_oidc_acr)}"}


@pytest.fixture
def case(db):
    student = User.objects.create_user(email="student@example.test", role=Role.STUDENT)
    reviewer = User.objects.create_user(email="reviewer@example.test", role=Role.REVIEWER, last_oidc_acr="cs-loa2")
    scheme = ScholarshipScheme.objects.create(code="ocr-test", deadline="2030-01-01")
    app = Application.objects.create(
        applicant=student, assigned_reviewer=reviewer, scheme=scheme, status=ApplicationStatus.SUBMITTED,
    )
    return app, student, reviewer


def upload(client, app, student, data, *, file_name="income.pdf", content_type="application/pdf",
           doc_type="INCOME_CERTIFICATE"):
    response = client.post("/api/v1/documents/upload/", {
        "application_id": str(app.pk), "doc_type": doc_type,
        "file": SimpleUploadedFile(file_name, data, content_type=content_type),
    }, **bearer(student))
    assert response.status_code == 202
    return response


def text_pdf():
    stream = b"BT /F1 22 Tf 50 300 Td (Annual income: 180000) Tj 0 -40 Td (Scholarship certificate sample) Tj ET"
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 400] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    )
    document = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(document))
        document += b"%d 0 obj\n" % index + obj + b"\nendobj\n"
    xref = len(document)
    document += b"xref\n0 6\n0000000000 65535 f \n"
    for offset in offsets:
        document += b"%010d 00000 n \n" % offset
    document += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
    return bytes(document)


@pytest.fixture
def signed_credential(tmp_path):
    pytest.importorskip("pyhanko")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.sign import signers

    now = datetime.now(utc.utc).replace(microsecond=0)
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Credential testing root")])

    def cert(subject, issuer, public_key, *, is_ca):
        return (
            x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
            .public_key(public_key).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3))
            .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(True, not is_ca, False, False, False, is_ca, is_ca, False, False),
                           critical=True)
            .sign(root_key, hashes.SHA256())
        )

    root = cert(root_name, root_name, root_key.public_key(), is_ca=True)
    leaf = cert(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Example certificate issuer")]),
                root_name, leaf_key.public_key(), is_ca=False)
    (tmp_path / "root.pem").write_bytes(root.public_bytes(serialization.Encoding.PEM))
    key_file = tmp_path / "signing.key"
    key_file.write_bytes(leaf_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    leaf_file = tmp_path / "signing.pem"
    leaf_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    signer = signers.SimpleSigner.load(str(key_file), str(leaf_file))
    output = io.BytesIO()
    signers.sign_pdf(
        IncrementalPdfFileWriter(io.BytesIO(text_pdf())),
        signature_meta=signers.PdfSignatureMetadata(field_name="CredentialSignature"),
        signer=signer, output=output,
    )

    def publish_crl(*, revoked=False, expired=False):
        next_update = now - timedelta(minutes=10) if expired else now + timedelta(hours=2)
        builder = (x509.CertificateRevocationListBuilder().issuer_name(root_name)
                   .last_update(now - timedelta(hours=1)).next_update(next_update))
        if revoked:
            builder = builder.add_revoked_certificate(
                x509.RevokedCertificateBuilder().serial_number(leaf.serial_number)
                .revocation_date(now - timedelta(minutes=20)).build()
            )
        (tmp_path / "issuer.crl").write_bytes(builder.sign(root_key, hashes.SHA256()).public_bytes(
            serialization.Encoding.DER,
        ))

    fingerprint = leaf.fingerprint(hashes.SHA256()).hex()
    config = tmp_path / "trust.json"
    config.write_text(json.dumps({
        "roots": ["root.pem"],
        "crls": ["issuer.crl"],
        "issuers": {
            fingerprint: {"issuer": "fixture-issuer", "tenants": ["fixture-tenant"],
                          "documentTypes": ["INCOME_CERTIFICATE"]},
        },
    }), encoding="utf-8")
    publish_crl()
    return output.getvalue(), config, now, fingerprint, publish_crl


def test_original_signed_pdf_requires_tenant_pin_integrity_and_fresh_revocation(signed_credential):
    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter

    from services.ocr.credential import check

    data, config, now, fingerprint, publish_crl = signed_credential
    identity = ("fixture-tenant", "INCOME_CERTIFICATE")
    valid = check(data, config, *identity, now=now)
    assert valid["status"] == "SIGNATURE_VALID"
    assert valid["signerFingerprint"] == fingerprint
    assert datetime.fromisoformat(valid["validUntil"]) == now + timedelta(hours=2)
    assert check(text_pdf(), config, *identity, now=now)["reason"] == "NO_PDF_SIGNATURE"
    assert check(data, None, *identity, now=now)["reason"] == "ISSUER_TRUST_NOT_CONFIGURED"
    assert check(data, config, "other-tenant", identity[1], now=now)["reason"] == "ISSUER_NOT_APPROVED"
    assert check(data, config, identity[0], "MARKSHEET_10TH", now=now)["reason"] == "ISSUER_NOT_APPROVED"

    altered = data.replace(b"180000", b"190000", 1)
    assert altered != data
    assert check(altered, config, *identity, now=now)["status"] == "REVIEW_REQUIRED"
    appended = io.BytesIO()
    revision = IncrementalPdfFileWriter(io.BytesIO(data))
    revision.root[generic.pdf_name("/Lang")] = generic.pdf_string("en-IN")
    revision.update_root()
    revision.write(appended)
    assert check(appended.getvalue(), config, *identity, now=now)["reason"] == "FILE_NOT_FULLY_SIGNED"
    publish_crl(revoked=True)
    assert check(data, config, *identity, now=now)["status"] == "REVIEW_REQUIRED"
    publish_crl(expired=True)
    assert check(data, config, *identity, now=now)["reason"] == "REVOCATION_DATA_UNAVAILABLE"


@override_settings(AUTH_JWT_SECRET=JWT_SECRET, OIDC_REQUIRED_ACR="cs-loa2", DOCUMENT_OCR_ENABLED=True)
def test_ocr_lease_fences_expired_workers_and_replaced_documents(client, case):
    app, student, _ = case
    response = upload(client, app, student, b"%PDF-1.4 fixture bytes")
    document_id = response.json()["document"]["id"]
    assert client.get(response["Location"], **bearer(student)).json()["ocr"]["status"] == "QUEUED"
    first = ocr_jobs.claim()
    assert str(first.pk) == document_id
    DocumentOCR.objects.filter(pk=first.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    second = ocr_jobs.claim()
    assert second.lease != first.lease
    result = {"pages": [], "reason": "NO_READABLE_TEXT"}
    ocr_jobs.finish(first, result=result)
    assert DocumentOCR.objects.get(pk=first.pk).state == "PROCESSING"
    upload(client, app, student, b"%PDF-1.4 replacement bytes")
    ocr_jobs.finish(second, result=result)
    assert DocumentOCR.objects.get(pk=first.pk).state == "SUPERSEDED"
    assert Document.objects.get(pk=first.pk).status == Document.DocStatus.UPLOADED


@override_settings(AUTH_JWT_SECRET=JWT_SECRET, OIDC_REQUIRED_ACR="cs-loa2", DOCUMENT_OCR_ENABLED=True,
                   DOCUMENT_OCR_LANGUAGES="eng")
def test_worker_reads_real_scan_and_preserves_human_decision_authority(client, case):
    if shutil.which("tesseract") is None:
        pytest.skip("Run the OCR container to exercise the native engine.")
    pil_image = pytest.importorskip("PIL.Image")
    image_draw = pytest.importorskip("PIL.ImageDraw")
    pytest.importorskip("pypdfium2")
    app, student, reviewer = case
    image = pil_image.new("RGB", (1000, 400), "white")
    image_draw.Draw(image).text((70, 120), "Annual income: 180000\nScholarship certificate sample",
                                fill="black", font_size=42)
    data = io.BytesIO()
    image.save(data, format="PNG")
    response = upload(client, app, student, data.getvalue(), file_name="income.png", content_type="image/png")
    assert ocr_jobs.process_one() is True
    own = client.get(response["Location"], **bearer(student)).json()
    assert own["status"] == "OCR_DONE"
    assert own["ocr"]["status"] == "SUCCEEDED"
    assert own["credentialVerification"]["reason"] == "IMAGE_NEEDS_SOURCE_CHECK"
    assert "pages" not in own["ocr"]
    assert own["extractedFields"][0]["fieldName"] == "annual_income"
    assert own["extractedFields"][0]["extractedValue"] == "180000"
    assert own["extractedFields"][0]["correctedValue"] is None
    staff = client.get(response["Location"], **bearer(reviewer)).json()
    assert staff["ocr"]["pages"][0]["engine"] == "tesseract"
    assert staff["extractedFields"][0]["boundingBox"] is not None
    app.refresh_from_db()
    assert app.rule_engine_result == "REVIEW_REQUIRED"


@override_settings(AUTH_JWT_SECRET=JWT_SECRET, OIDC_REQUIRED_ACR="cs-loa2", DOCUMENT_OCR_ENABLED=True)
def test_worker_extracts_embedded_pdf_text(client, case):
    pytest.importorskip("PIL")
    pytest.importorskip("pypdfium2")
    app, student, reviewer = case
    response = upload(client, app, student, text_pdf())
    assert ocr_jobs.process_one() is True
    detail = client.get(response["Location"], **bearer(reviewer)).json()
    page = detail["ocr"]["pages"][0]
    assert page["engine"] == "pdfium-text"
    assert "Annual income: 180000" in page["text"]
    assert detail["extractedFields"][0]["extractedValue"] == "180000"


@override_settings(AUTH_JWT_SECRET=JWT_SECRET, OIDC_REQUIRED_ACR="cs-loa2", DOCUMENT_OCR_ENABLED=True)
def test_signed_credential_run_records_authenticity_without_accepting_ocr_fields(client, case, signed_credential):
    pytest.importorskip("PIL")
    pytest.importorskip("pypdfium2")
    data, config, _, fingerprint, _ = signed_credential
    app, student, reviewer = case
    for user in (student, reviewer):
        user.tenant_id = "fixture-tenant"
        user.save(update_fields=["tenant_id"])
    with override_settings(DOCUMENT_CREDENTIAL_TRUST_CONFIG=str(config)):
        response = upload(client, app, student, data)
        assert ocr_jobs.process_one() is True
    url = response["Location"]
    detail = client.get(url, **bearer(reviewer)).json()
    assert detail["ocr"]["status"] == "SUCCEEDED"
    assert detail["extractedFields"][0]["extractedValue"] == "180000"
    signature = detail["credentialVerification"]
    assert signature["status"] == "SIGNATURE_VALID"
    assert signature["issuer"] == "fixture-issuer"
    assert signature["documentSha256"] == response.json()["document"]["sha256"]
    assert signature["signerFingerprint"] == fingerprint
    assert "signerFingerprint" not in client.get(url, **bearer(student)).json()["credentialVerification"]
    assert not any(field["isCorrected"] for field in detail["extractedFields"])
    assert app.workflow_events.filter(event="document.credential_signature_checked").count() == 1
    app.refresh_from_db()
    assert app.rule_engine_result == "REVIEW_REQUIRED"

    run = DocumentOCR.objects.get(pk=detail["id"])
    run.credential_check["validUntil"] = (timezone.now() - timedelta(seconds=1)).isoformat()
    run.save(update_fields=["credential_check"])
    expired = client.get(url, **bearer(reviewer)).json()["credentialVerification"]
    assert expired["status"] == "REVIEW_REQUIRED"
    assert expired["reason"] == "SIGNATURE_EVIDENCE_EXPIRED"


def test_bundled_onnx_models_and_unreadable_image_route():
    if not settings.DOCUMENT_OCR_MODEL_DIR or shutil.which("tesseract") is None:
        pytest.skip("Run the OCR container with bundled models.")
    pil_image = pytest.importorskip("PIL.Image")
    image_draw = pytest.importorskip("PIL.ImageDraw")
    image_filter = pytest.importorskip("PIL.ImageFilter")
    from services.ocr.engine import image_ocr, onnx_engine, recognize_onnx

    image = pil_image.new("RGB", (1000, 400), "white")
    image_draw.Draw(image).text((70, 120), "Annual income: 180000\nScholarship certificate sample",
                                fill="black", font_size=42)
    model_dir = Path(settings.DOCUMENT_OCR_MODEL_DIR)
    english = recognize_onnx(image, onnx_engine("en", model_dir))
    assert any("180000" in line["text"] for line in english)
    assert recognize_onnx(image, onnx_engine("devanagari", model_dir))
    _, reason = image_ocr(1, image.filter(image_filter.GaussianBlur(16)), "eng", model_dir, {})
    assert reason in {"NO_READABLE_TEXT", "LOW_CONFIDENCE", "FALLBACK_REVIEW"}


@override_settings(AUTH_JWT_SECRET=JWT_SECRET, OIDC_REQUIRED_ACR="cs-loa2")
def test_official_lookup_requires_owner_consent_and_records_manual_evidence(client, case):
    app, student, reviewer = case
    uploaded = upload(client, app, student, b"%PDF-1.4 evidence fixture")
    url = uploaded["Location"] + "source-checks/"
    payload = {"source": "DIGI_PUNJAB", "consent": True}
    assert client.get(url, **bearer(student)).json()["sources"][0]["code"] == "DIGI_PUNJAB"
    assert client.post(url, payload, content_type="application/json", **bearer(reviewer)).status_code == 403
    assert client.post(url, {**payload, "consent": False}, content_type="application/json",
                       **bearer(student)).status_code == 400

    authorized = client.post(url, payload, content_type="application/json", **bearer(student))
    assert authorized.status_code == 201
    duplicate = client.post(url, payload, content_type="application/json", **bearer(student))
    assert duplicate.status_code == 200
    assert duplicate.json()["id"] == authorized.json()["id"]
    check_url = f"{url}{authorized.json()['id']}/"
    finding = {"outcome": "MATCH_RECORDED", "reference": "INTERNAL-CASE-7", "rationale": "Portal fields matched."}
    headers = {**bearer(reviewer), "HTTP_IF_MATCH": uploaded["ETag"]}
    assert client.delete(check_url, **bearer(student)).json()["consentStatus"] == "REVOKED"
    assert client.patch(check_url, finding, content_type="application/json", **headers).status_code == 409

    renewed = client.post(url, payload, content_type="application/json", **bearer(student)).json()
    check_url = f"{url}{renewed['id']}/"
    DocumentSourceCheck.objects.filter(pk=renewed["id"]).update(
        consent_expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert client.patch(check_url, finding, content_type="application/json", **headers).status_code == 409

    active = client.post(url, payload, content_type="application/json", **bearer(student)).json()
    check_url = f"{url}{active['id']}/"
    assert client.patch(check_url, {**finding, "outcome": "VERIFIED"}, content_type="application/json",
                        **headers).status_code == 400
    recorded = client.patch(check_url, finding, content_type="application/json", **headers)
    assert recorded.status_code == 200
    assert recorded.json()["method"] == "REVIEWER_RECORDED"
    assert recorded.json()["outcome"] == "MATCH_RECORDED"
    assert recorded.json()["documentSha256"] == uploaded.json()["document"]["sha256"]
    student_check = client.get(url, **bearer(student)).json()["checks"][0]
    assert "reference" not in student_check and "rationale" not in student_check
    assert client.get(uploaded["Location"], **bearer(student)).json()["status"] == "UPLOADED"


@override_settings(AUTH_JWT_SECRET=JWT_SECRET, OIDC_REQUIRED_ACR="cs-loa2")
def test_source_catalog_filters_by_issuer_and_document_type(client, case):
    app, student, reviewer = case
    uploaded = upload(client, app, student, b"%PDF-1.4 multistate evidence fixture")
    url = uploaded["Location"] + "source-checks/"
    headers = bearer(student)
    assert client.get(url, {"jurisdiction": "delhi/other"}, **headers).status_code == 400
    assert client.get(url, {"jurisdiction": "west-bengal"}, **headers).json()["sources"] == []

    sources = client.get(url, {"jurisdiction": "bihar"}, **headers).json()["sources"]
    assert len(sources) == 1
    assert sources[0]["code"] == "BIHAR_RTPS"
    assert sources[0]["jurisdiction"] == "bihar"
    assert sources[0]["officialUrl"].startswith("https://rtps.bihar.gov.in/")
    refused = client.post(url, {"source": "WEST_BENGAL_OSCAR", "consent": True},
                          content_type="application/json", **headers)
    assert refused.status_code == 400
    consent = client.post(url, {"source": "BIHAR_RTPS", "consent": True},
                          content_type="application/json", **headers)
    assert consent.status_code == 201
    recorded = client.patch(
        f"{url}{consent.json()['id']}/",
        {"outcome": "MATCH_RECORDED", "reference": "CASE-EVIDENCE-1", "rationale": "Bihar RTPS fields matched."},
        content_type="application/json", HTTP_IF_MATCH=uploaded["ETag"], **bearer(reviewer),
    )
    assert recorded.status_code == 200
    assert recorded.json()["method"] == "REVIEWER_RECORDED"

    marksheet = upload(client, app, student, b"%PDF-1.4 academic fixture", doc_type="MARKSHEET_12TH")
    options = client.get(marksheet["Location"] + "source-checks/", {"jurisdiction": "bihar"}, **headers)
    assert [source["code"] for source in options.json()["sources"]] == ["DIGILOCKER_NAD"]
