import hashlib
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.documents.models import Application, Document, DocumentType
from apps.documents.scanning import scan_upload
from apps.documents.storage import b2_client, inspected_upload, read_document, store_document
from apps.identity.models import User
from apps.schemes.models import ScholarshipScheme
from certischolar.api import APIError


@pytest.mark.django_db
@override_settings(
    DEBUG=False, TESTING=False, DOCUMENT_STORAGE="b2", DOCUMENT_B2_BUCKET="private-fixture",
    DOCUMENT_B2_REGION="us-west-004", DOCUMENT_B2_KEY_ID="test-key-id",
    DOCUMENT_B2_APPLICATION_KEY="test-application-key", DOCUMENT_CLAMD_SOCKET="/run/clamav/clamd.sock",
)
def test_production_readiness_accepts_b2_and_rejects_missing_secrets(client):
    assert client.get("/readyz").status_code == 200
    with override_settings(DOCUMENT_B2_APPLICATION_KEY=""):
        assert client.get("/readyz").status_code == 503
    with override_settings(DOCUMENT_STORAGE="database"):
        assert client.get("/readyz").status_code == 503


@pytest.fixture
def private_document(db):
    data = b"%PDF-1.4 file fixture"
    owner = User.objects.create_user(email="storage@example.test", full_name="Storage fixture")
    scheme = ScholarshipScheme.objects.create(code="storage-fixture", deadline="2030-01-01")
    app = Application.objects.create(applicant=owner, scheme=scheme)
    document = Document(
        application=app, doc_type=DocumentType.INCOME_CERTIFICATE, file_name="private.pdf",
        file_size=len(data), mime_type="application/pdf", storage_key="documents/test-private-key",
        sha256_checksum=hashlib.sha256(data).hexdigest(),
    )
    return document, data


@pytest.mark.django_db
@override_settings(DOCUMENT_STORAGE="s3", DOCUMENT_S3_BUCKET="local-test-bucket")
def test_s3_storage_binds_original_to_version_and_checksum(monkeypatch, private_document):
    boto = MagicMock()
    monkeypatch.setattr("apps.documents.storage.storage_client", lambda: boto)
    boto.put_object.return_value = {"VersionId": "fixture-version"}
    document, data = private_document
    boto.get_object.return_value = {"Body": BytesIO(data)}
    store_document(document, data)
    assert document.storage_backend == Document.Storage.S3
    assert boto.put_object.call_args.kwargs["IfNoneMatch"] == "*"
    assert boto.put_object.call_args.kwargs["Metadata"] == {"sha256": document.sha256_checksum}
    with override_settings(DOCUMENT_STORAGE="b2"):
        assert read_document(document) == data
    boto.get_object.assert_called_once_with(Bucket="local-test-bucket", Key=document.storage_key, VersionId="fixture-version")
    boto.get_object.return_value = {"Body": BytesIO(b"%PDF-1.4 other fixture")}
    with pytest.raises(APIError) as mismatch:
        read_document(document)
    assert mismatch.value.status == 503


@pytest.mark.django_db
@override_settings(DOCUMENT_STORAGE="b2", DOCUMENT_B2_BUCKET="b2-test-bucket")
def test_b2_storage_reconciles_a_timed_out_put_and_reads_the_exact_version(monkeypatch, private_document):
    boto = MagicMock()
    monkeypatch.setattr("apps.documents.storage.b2_client", lambda: boto)
    document, data = private_document
    digest = document.sha256_checksum
    boto.head_object.side_effect = [
        ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject"),
        {"VersionId": "b2-version", "ContentLength": len(data), "Metadata": {"sha256": digest},
         "ServerSideEncryption": "AES256"},
    ]
    boto.put_object.side_effect = ReadTimeoutError(endpoint_url="https://s3.us-west-004.backblazeb2.com")

    with pytest.raises(APIError) as timeout:
        store_document(document, data)
    assert timeout.value.status == 503
    assert not Document.objects.filter(pk=document.pk).exists()

    store_document(document, data)
    document.refresh_from_db()
    assert document.storage_backend == Document.Storage.B2
    assert document.storage_version == "b2-version"
    boto.put_object.assert_called_once_with(
        Bucket="b2-test-bucket", Key=document.storage_key, Body=data, ContentType="application/pdf",
        ACL="private", ServerSideEncryption="AES256", Metadata={"sha256": digest},
    )
    boto.get_object.return_value = {"Body": BytesIO(data)}
    assert read_document(document) == data
    boto.get_object.assert_called_once_with(
        Bucket="b2-test-bucket", Key=document.storage_key, VersionId="b2-version",
    )
    boto.get_object.return_value = {"Body": BytesIO(b"x" * len(data))}
    with pytest.raises(APIError) as corrupted:
        read_document(document)
    assert corrupted.value.status == 503


@pytest.mark.django_db
@override_settings(DOCUMENT_STORAGE="b2", DOCUMENT_B2_BUCKET="b2-test-bucket")
def test_b2_requires_a_versioned_object_and_never_overwrites_mismatched_metadata(monkeypatch, private_document):
    boto = MagicMock()
    monkeypatch.setattr("apps.documents.storage.b2_client", lambda: boto)
    document, data = private_document
    boto.head_object.return_value = {
        "VersionId": "different-object", "ContentLength": len(data), "Metadata": {"sha256": "0" * 64},
        "ServerSideEncryption": "AES256",
    }
    with pytest.raises(APIError) as mismatch:
        store_document(document, data)
    assert mismatch.value.status == 503
    boto.put_object.assert_not_called()

    boto.head_object.side_effect = ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
    boto.put_object.return_value = {}
    with pytest.raises(APIError) as missing_version:
        store_document(document, data)
    assert missing_version.value.status == 503
    assert not Document.objects.filter(pk=document.pk).exists()


@override_settings(DOCUMENT_B2_BUCKET="b2-test-bucket", DOCUMENT_B2_REGION="us-west-004",
                   DOCUMENT_B2_KEY_ID="b2-test-key", DOCUMENT_B2_APPLICATION_KEY="b2-test-secret")
def test_b2_client_uses_its_own_credentials_and_backblaze_endpoint():
    client = b2_client()
    assert client.meta.endpoint_url == "https://s3.us-west-004.backblazeb2.com"
    assert client.meta.config.region_name == "us-west-004"
    assert client.meta.config.request_checksum_calculation == "when_required"

    class RequestCaptured(Exception):
        pass

    def capture_request(request, **kwargs):
        raise RequestCaptured(request)

    client.meta.events.register("before-send.s3.PutObject", capture_request)
    try:
        with pytest.raises(RequestCaptured) as sent:
            client.put_object(Bucket="b2-test-bucket", Key="documents/test", Body=b"fixture", ACL="private",
                              ServerSideEncryption="AES256")
    finally:
        client.meta.events.unregister("before-send.s3.PutObject", capture_request)
    request = sent.value.args[0]
    assert request.url == "https://s3.us-west-004.backblazeb2.com/b2-test-bucket/documents/test"
    assert b"Credential=b2-test-key/" in request.headers["Authorization"]
    assert request.headers["X-Amz-Content-SHA256"] == hashlib.sha256(b"fixture").hexdigest().encode()
    assert request.headers["X-Amz-ACL"] == b"private"
    assert request.headers.get("X-Amz-Checksum-Crc32") is None

    with override_settings(DOCUMENT_B2_REGION="us-west-004.example.test"):
        with pytest.raises(APIError) as invalid_region:
            b2_client()
    assert invalid_region.value.status == 503
    with override_settings(DOCUMENT_B2_APPLICATION_KEY=""):
        with pytest.raises(APIError) as missing_key:
            b2_client()
    assert missing_key.value.status == 503


def test_upload_checks_file_signature():
    with pytest.raises(APIError) as mismatch:
        inspected_upload(SimpleUploadedFile("file.pdf", b"plain text fixture", content_type="application/pdf"))
    assert mismatch.value.status == 415


@pytest.mark.parametrize(("reply", "status"), [(b"stream: OK", 200), (b"stream: test FOUND", 422), (b"invalid", 503)])
@override_settings(DOCUMENT_CLAMD_SOCKET="/run/clamd.sock")
def test_scanner_requires_definitive_verdict(monkeypatch, reply, status):
    monkeypatch.setattr("apps.documents.scanning.scanner_socket", MagicMock())
    monkeypatch.setattr("apps.documents.scanning.scan_stream", lambda *_: reply)
    if status == 200:
        scan_upload(b"sample")
    else:
        with pytest.raises(APIError) as failure:
            scan_upload(b"sample")
        assert failure.value.status == status


@pytest.mark.django_db
@override_settings(
    DEBUG=False, TESTING=False, DOCUMENT_STORAGE="b2", DOCUMENT_B2_BUCKET="private-fixture",
    DOCUMENT_B2_REGION="us-west-004", DOCUMENT_B2_KEY_ID="test-key-id",
    DOCUMENT_B2_APPLICATION_KEY="test-application-key", DOCUMENT_CLAMD_SOCKET="",
    DOCUMENT_SCAN_REQUIRED=False,
)
def test_production_opt_out_scan_allows_b2_readiness_and_upload(client):
    assert client.get("/readyz").status_code == 200
    scan_upload(b"%PDF-1.4")
    with override_settings(DOCUMENT_SCAN_REQUIRED=True):
        assert client.get("/readyz").status_code == 503
        with pytest.raises(APIError) as blocked:
            scan_upload(b"%PDF-1.4")
        assert blocked.value.status == 503
