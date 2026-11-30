"""Bounded malware scan through a local clamd Unix socket."""

import logging
import socket
import struct
import time

from django.conf import settings

from certischolar.api import APIError

LOGGER = logging.getLogger(__name__)
SCAN_TIMEOUT = 8
CHUNK_BYTES = 128 * 1024


def malware_scan_configured():
    """Return True when ClamAV is configured or scan enforcement is explicitly opted out."""
    return bool(settings.DOCUMENT_CLAMD_SOCKET) or not getattr(settings, "DOCUMENT_SCAN_REQUIRED", True)


def scan_upload(data):
    path = settings.DOCUMENT_CLAMD_SOCKET
    if not path:
        if settings.DEBUG or settings.TESTING or not getattr(settings, "DOCUMENT_SCAN_REQUIRED", True):
            return
        raise APIError(503, "Document scanning is unavailable.")

    try:
        with scanner_socket() as connection:
            reply = scan_stream(connection, path, data)
    except OSError as exc:
        LOGGER.warning("document_scan_unavailable error_type=%s", type(exc).__name__)
        raise APIError(503, "Document scanning is unavailable.") from None
    if reply == b"stream: OK":
        return
    if reply.startswith(b"stream: ") and reply.endswith(b" FOUND"):
        raise APIError(422, "The uploaded file failed the security scan.")
    raise APIError(503, "The document scan could not be confirmed.")


def scanner_socket():
    family = getattr(socket, "AF_UNIX", None)
    if family is None:
        raise OSError("Unix-domain sockets are unavailable")
    return socket.socket(family, socket.SOCK_STREAM)


def scan_stream(connection, path, data):
    deadline = time.monotonic() + SCAN_TIMEOUT

    def bound_next_operation():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("document scan deadline exceeded")
        connection.settimeout(remaining)

    bound_next_operation()
    connection.connect(path)
    connection.sendall(b"zINSTREAM\x00")
    for start in range(0, len(data), CHUNK_BYTES):
        chunk = data[start:start + CHUNK_BYTES]
        bound_next_operation()
        connection.sendall(struct.pack(">I", len(chunk)) + chunk)
    bound_next_operation()
    connection.sendall(b"\x00" * 4)
    reply = bytearray()
    while len(reply) < 4096:
        bound_next_operation()
        chunk = connection.recv(4096 - len(reply))
        if not chunk:
            break
        reply.extend(chunk)
        if b"\x00" in reply:
            return bytes(reply.split(b"\x00", 1)[0])
    return b""
