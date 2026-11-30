"""Private document storage. Original bytes are never served inline."""

import base64
import hashlib
import logging
import re
from functools import lru_cache
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings

from certischolar.api import APIError

from .models import Document, DocumentContent

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
LOGGER = logging.getLogger(__name__)


def inspected_upload(uploaded):
    if uploaded.size > MAX_UPLOAD_BYTES:
        raise APIError(413, "Uploaded files are limited to 10 MiB.")
    data = uploaded.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise APIError(413, "Uploaded files are limited to 10 MiB.")
    signatures = (
        (b"%PDF-", "application/pdf"),
        (bytes.fromhex("89504e470d0a1a0a"), "image/png"),
        (bytes.fromhex("ffd8ff"), "image/jpeg"),
    )
    content_type = next((mime for signature, mime in signatures if data.startswith(signature)), None)
    if not content_type or uploaded.content_type != content_type:
        raise APIError(415, "The file signature must match a PDF, PNG, or JPEG upload.")
    return data, content_type, hashlib.sha256(data).hexdigest()


@lru_cache(maxsize=4)
def s3_client(endpoint, region):
    return boto3.client(
        "s3",
        endpoint_url=endpoint or None,
        region_name=region or None,
        config=Config(signature_version="s3v4", connect_timeout=3, read_timeout=5,
                      retries={"total_max_attempts": 2, "mode": "standard"}),
    )


def storage_client():
    if not private_storage_configured(Document.Storage.S3):
        raise APIError(503, "Private document storage is unavailable.")
    return s3_client(settings.DOCUMENT_S3_ENDPOINT, settings.DOCUMENT_S3_REGION)


@lru_cache(maxsize=1)
def b2_s3_client(region, key_id, application_key):
    return boto3.client(
        "s3",
        endpoint_url=f"https://s3.{region}.backblazeb2.com",
        region_name=region,
        aws_access_key_id=key_id,
        aws_secret_access_key=application_key,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path", "payload_signing_enabled": True},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            connect_timeout=3,
            read_timeout=5,
            # A timed-out write may have created a version. Reconcile it on the next request.
            retries={"total_max_attempts": 1, "mode": "standard"},
        ),
    )


def b2_client():
    if not private_storage_configured(Document.Storage.B2):
        raise APIError(503, "Private document storage is unavailable.")
    return b2_s3_client(settings.DOCUMENT_B2_REGION, settings.DOCUMENT_B2_KEY_ID, settings.DOCUMENT_B2_APPLICATION_KEY)


def private_storage_configured(mode):
    if mode == Document.Storage.B2:
        return bool(
            settings.DOCUMENT_B2_BUCKET and settings.DOCUMENT_B2_KEY_ID and settings.DOCUMENT_B2_APPLICATION_KEY
            and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", settings.DOCUMENT_B2_REGION)
        )
    if mode == Document.Storage.S3:
        endpoint = settings.DOCUMENT_S3_ENDPOINT
        try:
            return bool(settings.DOCUMENT_S3_BUCKET and (not endpoint or urlsplit(endpoint).scheme == "https"))
        except ValueError:
            return False
    return False


def store_document(document, data):
    mode = settings.DOCUMENT_STORAGE
    if mode == Document.Storage.DATABASE and (settings.DEBUG or settings.TESTING):
        document.storage_backend = mode
        document.save(force_insert=True)
        DocumentContent.objects.create(document=document, content=data)
        return
    document.storage_backend = mode
    document.storage_version = store_private_object(document, data)
    document.save(force_insert=True)


def store_private_object(record, data):
    mode = record.storage_backend
    if mode not in (Document.Storage.S3, Document.Storage.B2):
        raise APIError(503, "Private document storage is unavailable.")
    try:
        return store_in_b2(record, data) if mode == Document.Storage.B2 else store_in_s3(record, data)
    except (BotoCoreError, ClientError) as exc:
        LOGGER.warning("document_storage_write_failed backend=%s error_type=%s", mode, type(exc).__name__)
        raise APIError(503, "Private document storage is unavailable.") from None


def store_in_s3(document, data):
    bucket = settings.DOCUMENT_S3_BUCKET
    checksum = document.sha256_checksum
    client = storage_client()
    encryption = {}
    if settings.DOCUMENT_S3_KMS_KEY:
        encryption = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": settings.DOCUMENT_S3_KMS_KEY}
    try:
        response = client.put_object(
            Bucket=bucket, Key=document.storage_key, Body=data,
            ContentType=document.mime_type, IfNoneMatch="*",
            ChecksumSHA256=base64.b64encode(bytes.fromhex(checksum)).decode("ascii"),
            Metadata={"sha256": checksum}, **encryption,
        )
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
            raise
        response = client.head_object(Bucket=bucket, Key=document.storage_key)
        if response.get("ContentLength") != len(data) or response.get("Metadata", {}).get("sha256") != checksum:
            raise APIError(503, "Stored content could not be confirmed.") from None
    return response.get("VersionId") or ""


def store_in_b2(document, data):
    client = b2_client()
    params = {"Bucket": settings.DOCUMENT_B2_BUCKET, "Key": document.storage_key}
    checksum = document.sha256_checksum
    # Intake serializes writes per application. The content-addressed key lets a retry
    # recover an upload that reached B2 before the database transaction committed.
    try:
        response = client.head_object(**params)
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 404:
            raise
        response = client.put_object(
            **params, Body=data, ContentType=document.mime_type, ACL="private",
            ServerSideEncryption="AES256", Metadata={"sha256": checksum},
        )
    else:
        if (response.get("ContentLength") != len(data) or response.get("Metadata", {}).get("sha256") != checksum
                or response.get("ServerSideEncryption") != "AES256"):
            raise APIError(503, "Stored content could not be confirmed.")
    version = response.get("VersionId")
    if not version or version == "null":
        raise APIError(503, "Stored content version could not be confirmed.")
    return version


def read_document(document):
    mode = document.storage_backend
    if mode == Document.Storage.DATABASE:
        if not (settings.DEBUG or settings.TESTING):
            raise APIError(404, "Document content is unavailable. A new copy must be uploaded.")
        content = DocumentContent.objects.filter(document=document).values_list("content", flat=True).first()
        return checked_content(document, bytes(content) if content is not None else b"")
    return read_private_object(document)


def read_private_object(document):
    mode = document.storage_backend
    if mode in (Document.Storage.S3, Document.Storage.B2):
        bucket = settings.DOCUMENT_S3_BUCKET
        if mode == Document.Storage.B2:
            if not document.storage_version or document.storage_version == "null":
                raise APIError(503, "Stored content version could not be confirmed.")
            bucket = settings.DOCUMENT_B2_BUCKET
        params = {"Bucket": bucket, "Key": document.storage_key}
        if document.storage_version:
            params["VersionId"] = document.storage_version
        try:
            client = b2_client() if mode == Document.Storage.B2 else storage_client()
            stream = client.get_object(**params)["Body"]
            try:
                data = stream.read(MAX_UPLOAD_BYTES + 1)
            finally:
                stream.close()
        except (BotoCoreError, ClientError) as exc:
            LOGGER.warning("document_storage_read_failed backend=%s error_type=%s", mode, type(exc).__name__)
            raise APIError(503, "Private document storage is unavailable.") from None
    else:
        raise APIError(404, "Document content is unavailable. A new copy must be uploaded.")
    return checked_content(document, data)


def checked_content(document, data):
    if len(data) != document.file_size or hashlib.sha256(data).hexdigest() != document.sha256_checksum:
        raise APIError(503, "Stored content could not be confirmed.")
    return data
