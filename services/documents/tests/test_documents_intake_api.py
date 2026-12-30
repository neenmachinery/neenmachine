"""Public HTTP tests for NM-268 S2d raw document intake API.

All tests run strictly offline against synthetic payloads, in-memory fake keys,
and isolated scratch directories; zero live Keychain, live data, or network access.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import struct
import sys
import threading
import zlib
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx2
import nm_svc_documents.app as docs_app
import nm_svc_documents.intake as docs_intake
import pytest
from fastapi.testclient import TestClient
from nm_core.config import data_dir, log_dir
from nm_core.db import DatabaseBusy
from nm_core.errors import SafeError
from nm_core.keychain import UnsupportedPlatformKeyAdapter
from nm_svc_documents import (
    ALLOWED_MIMES,
    MAX_DOCUMENT_BYTES,
    MAX_EXTERNAL_ID_CHARS,
    MAX_INTAKE_BYTES,
    InMemoryKeyAdapter,
    IntakeParams,
    InvalidIntakeError,
    VaultError,
)
from starlette.datastructures import Headers

INTAKE_URL = "/documents/api/documents"

BODY_CANARY = b"SYNTHETIC-HTTP-BODY-CANARY-7731-DO-NOT-LEAK"
EXT_ID_CANARY = "imsg-canary-external-id-9981"
QUERY_CANARY = "SECRETQUERYCANARY8812"
MIME_CANARY = "secretmimecanary4419"
FILENAME_CANARY = "canary_passport_secret_2031.pdf"
EXCEPTION_CANARY = "SECRET-UNHANDLED-EXCEPTION-CANARY-6620"


def _minimal_png(extra_comment: bytes = BODY_CANARY) -> bytes:
    """Build a tiny valid PNG with an ancillary text chunk carrying synthetic bytes."""

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"tEXt", b"Comment\x00" + extra_comment)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def _minimal_jpeg(
    marker: int = 0xE0,
    extra: bytes = BODY_CANARY,
) -> bytes:
    body = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    com = b"\xff\xfe" + struct.pack(">H", len(extra) + 2) + extra
    return (
        b"\xff\xd8\xff"
        + bytes([marker])
        + struct.pack(">H", len(body) + 2)
        + body
        + com
        + b"\xff\xd9"
    )


def _minimal_webp(
    subchunk: bytes = b"VP8 ",
    extra: bytes = BODY_CANARY,
) -> bytes:
    payload = subchunk + struct.pack("<I", len(extra)) + extra
    riff_size = 4 + len(payload)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + payload


def _make_ftyp(
    major: bytes,
    compat: tuple[bytes, ...] = (),
    *,
    box_size: int | None = None,
    tail: bytes = BODY_CANARY,
) -> bytes:
    brands = b"".join(compat)
    computed = 16 + len(brands) if box_size is None else box_size
    return (
        struct.pack(">I", computed)
        + b"ftyp"
        + major
        + b"\x00\x00\x00\x00"
        + brands
        + tail
    )


def _minimal_pdf(version: bytes = b"1.4", extra: bytes = BODY_CANARY) -> bytes:
    return b"%PDF-" + version + b"\n% " + extra + b"\n%%EOF\n"


VALID_CLASS_PAYLOADS: dict[str, bytes] = {
    "application/pdf": _minimal_pdf(),
    "image/jpeg": _minimal_jpeg(),
    "image/png": _minimal_png(),
    "image/webp": _minimal_webp(),
    "image/heic": _make_ftyp(b"heic", (b"mif1", b"miaf")),
    "image/heif": _make_ftyp(b"mif1", (b"mif1", b"miaf")),
}


def _make_ready_app(
    tmp_path: Path,
    *,
    seed: bytes = b"s2d-intake-api-key-seed",
    db_name: str = "documents.db",
) -> tuple[Any, InMemoryKeyAdapter, Path]:
    db_path = tmp_path / db_name
    adapter = InMemoryKeyAdapter.from_seed(seed)
    app = docs_app.create_app(key_adapter=adapter, db_path=db_path)
    return app, adapter, db_path


def _row_counts(db_path: Path) -> tuple[int, int]:
    if not db_path.exists():
        return (0, 0)
    with closing(sqlite3.connect(db_path)) as conn:
        docs = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        jobs = conn.execute("SELECT COUNT(*) FROM document_jobs").fetchone()[0]
    return (docs, jobs)


def _checkpoint_raw_db_bytes(db_path: Path) -> bytes:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    blobs = bytearray()
    for sibling in sorted(db_path.parent.iterdir()):
        if sibling.is_file() and sibling.name.startswith(db_path.name):
            blobs.extend(sibling.read_bytes())
    return bytes(blobs)


def _assert_no_canary_leak(
    *,
    response: httpx2.Response | None = None,
    caplog: pytest.LogCaptureFixture | None = None,
    db_path: Path | None = None,
    canaries: tuple[bytes | str, ...] = (
        BODY_CANARY,
        EXT_ID_CANARY,
        QUERY_CANARY,
        MIME_CANARY,
        FILENAME_CANARY,
        EXCEPTION_CANARY,
    ),
) -> None:
    needles = [c.encode("utf-8") if isinstance(c, str) else c for c in canaries]
    if response is not None:
        resp_blob = (
            response.content + b"\n" + repr(dict(response.headers)).encode("utf-8")
        )
        for needle in needles:
            assert needle not in resp_blob
            assert needle.lower() not in resp_blob.lower()
    if caplog is not None:
        server_records = [
            record.getMessage()
            for record in caplog.records
            if not (
                record.name == "httpx2"
                or record.name.startswith("httpx2.")
                or record.name == "httpcore"
                or record.name.startswith("httpcore.")
            )
        ]
        log_blob = "\n".join(server_records).encode("utf-8")
        for needle in needles:
            assert needle not in log_blob
            assert needle.lower() not in log_blob.lower()
    service_log = log_dir() / "documents.log"
    if service_log.exists():
        service_log_blob = service_log.read_bytes()
        for needle in needles:
            assert needle not in service_log_blob
            assert needle.lower() not in service_log_blob.lower()
    if db_path is not None and db_path.exists():
        db_blob = _checkpoint_raw_db_bytes(db_path)
        for needle in needles:
            assert needle not in db_blob
            assert needle.lower() not in db_blob.lower()


def _assert_fixed_error_response(
    resp: httpx2.Response,
    *,
    status_code: int,
    expected_code: str,
) -> None:
    assert resp.status_code == status_code
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert set(body.keys()) == {"code", "detail"}
    assert body["code"] == expected_code
    assert isinstance(body["detail"], str) and body["detail"]


# ---------------------------------------------------------------------------
# 1. Every supported magic/MIME class + encrypted persistence + zero temp files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declared_header", "expected_mime", "payload", "source", "external_id"),
    [
        ("application/pdf", "application/pdf", _minimal_pdf(b"1.4"), "web", None),
        (
            "Application/PDF",
            "application/pdf",
            _minimal_pdf(b"1.7"),
            "imessage",
            "imsg:pdf-1.7:0",
        ),
        (
            "application/pdf; charset=binary",
            "application/pdf",
            _minimal_pdf(b"2.0"),
            "web",
            "web-pdf-20",
        ),
        ("application/pdf", "application/pdf", b"%PDF-1.7", "web", "min-pdf-8b"),
        ("image/jpeg", "image/jpeg", _minimal_jpeg(0xE0), "web", "jpg-jfif"),
        (
            "IMAGE/JPEG",
            "image/jpeg",
            _minimal_jpeg(0xE1),
            "imessage",
            "imsg:jpg-exif:1",
        ),
        (
            "image/jpeg",
            "image/jpeg",
            b"\xff\xd8\xff\xdb\x00\x04\x00\x00",
            "web",
            "jpg-dqt",
        ),
        ("image/png", "image/png", _minimal_png(), "web", "png-web-1"),
        ("image/webp", "image/webp", _minimal_webp(b"VP8 "), "web", "webp-vp8"),
        (
            "image/webp",
            "image/webp",
            _minimal_webp(b"VP8L"),
            "imessage",
            "imsg:webp-vp8l",
        ),
        ("image/webp", "image/webp", _minimal_webp(b"VP8X"), "web", "webp-vp8x"),
        (
            "image/heic",
            "image/heic",
            _make_ftyp(b"heic", (b"mif1", b"miaf")),
            "imessage",
            "imsg:heic-main",
        ),
        (
            "image/heic",
            "image/heic",
            _make_ftyp(b"heix", (b"mif1",)),
            "web",
            "heix-ext",
        ),
        (
            "image/heic",
            "image/heic",
            _make_ftyp(b"mif1", (b"mif1", b"heic")),
            "web",
            "mif1-heic",
        ),
        (
            "image/heif",
            "image/heif",
            _make_ftyp(b"mif1", (b"mif1", b"miaf")),
            "web",
            "heif-mif1",
        ),
        (
            "image/heif",
            "image/heif",
            _make_ftyp(b"heic", (b"mif1",)),
            "imessage",
            "imsg:heif-heic",
        ),
    ],
)
def test_supported_mime_and_magic_classes_encrypt_and_return_202(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    declared_header: str,
    expected_mime: str,
    payload: bytes,
    source: str,
    external_id: str | None,
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    caplog.set_level(logging.DEBUG)

    app, _, db_path = _make_ready_app(tmp_path)
    params = {"source": source}
    if external_id is not None:
        params["external_id"] = external_id

    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()
        resp = client.post(
            INTAKE_URL,
            params=params,
            content=payload,
            headers={"Content-Type": declared_header},
        )
        assert resp.status_code == 202
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert set(body.keys()) == {"id", "status"}
        assert body["id"].startswith("doc_")
        assert body["status"] == "processing"

        opened = app.state.store.open_document(body["id"])
        assert opened.original == payload
        assert opened.summary.mime == expected_mime
        assert opened.summary.source_kind == source
        assert opened.summary.state == "processing"
        assert opened.summary.review_state == "none"
        assert opened.summary.version == 1
        assert opened.metadata == {}
        assert opened.text is None

        job = app.state.store.get_job(body["id"])
        assert job is not None
        assert job.state == "pending"
        assert job.attempts == 0

    assert _row_counts(db_path) == (1, 1)
    assert list(isolated_tmp.iterdir()) == []
    extra_canaries: tuple[bytes | str, ...] = (BODY_CANARY,) + (
        (external_id,) if external_id is not None else ()
    )
    _assert_no_canary_leak(
        response=resp, caplog=caplog, db_path=db_path, canaries=extra_canaries
    )


def test_every_allowed_mime_has_valid_magic_class_and_exact_cross_mismatch_matrix(
    tmp_path: Path,
):
    assert set(VALID_CLASS_PAYLOADS.keys()) == ALLOWED_MIMES
    app, _, db_path = _make_ready_app(tmp_path)

    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()
        for declared_mime in sorted(ALLOWED_MIMES):
            for actual_mime, payload in sorted(VALID_CLASS_PAYLOADS.items()):
                if declared_mime == actual_mime:
                    continue
                # HEIC is a valid HEIF profile; all other cross-type pairs must fail.
                if declared_mime == "image/heif" and actual_mime == "image/heic":
                    continue
                resp = client.post(
                    INTAKE_URL,
                    params={"source": "web"},
                    content=payload,
                    headers={"Content-Type": declared_mime},
                )
                _assert_fixed_error_response(
                    resp, status_code=415, expected_code="mime_mismatch"
                )
                _assert_no_canary_leak(response=resp)

    assert _row_counts(db_path) == (0, 0)


# ---------------------------------------------------------------------------
# 2. Hostile magic spoofing, polyglots, malformed headers, and multipart refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declared_mime", "payload"),
    [
        # PDF spoofing / polyglots / truncation
        ("application/pdf", b"<html><script>alert(1)</script></html>" + BODY_CANARY),
        ("application/pdf", b"   %PDF-1.4\n" + BODY_CANARY),
        ("application/pdf", b"<html>%PDF-1.4\n" + BODY_CANARY),
        ("application/pdf", b"%PDF-"),
        ("application/pdf", b"%PDF-1.x\n" + BODY_CANARY),
        ("application/pdf", b"%PDF-9.9\n" + BODY_CANARY),
        ("application/pdf", b"%PDF-1.40\n" + BODY_CANARY),
        ("application/pdf", b"%PDF-1.4<html>" + BODY_CANARY),
        ("application/pdf", b"PK\x03\x04" + BODY_CANARY),
        # JPEG truncation / bad markers / spoofing
        ("image/jpeg", b"\xff\xd8\xff"),
        ("image/jpeg", b"\xff\xd8\xff\x00" + BODY_CANARY),
        ("image/jpeg", b"\xff\xd8\xff\xff" + BODY_CANARY),
        ("image/jpeg", b"\xff\xd8\x00\xe0" + BODY_CANARY),
        ("image/jpeg", b"GIF89a" + BODY_CANARY),
        # PNG truncation / corrupted signature / SVG
        ("image/png", b"\x89PNG\r\n\x1a"),
        ("image/png", b"\x89PNG\n\x1a\n" + BODY_CANARY),
        ("image/png", b"<svg xmlns='http://www.w3.org/2000/svg'>" + BODY_CANARY),
        # WebP spoofing (WAV, AVI, bad subchunk, zero size, truncated)
        ("image/webp", b"RIFF\x24\x00\x00\x00WAVEfmt " + BODY_CANARY),
        ("image/webp", b"RIFF\x24\x00\x00\x00AVI LIST" + BODY_CANARY),
        ("image/webp", b"RIFF\x24\x00\x00\x00WEBPJUNK" + BODY_CANARY),
        ("image/webp", b"RIFF\x00\x00\x00\x00WEBPVP8 " + BODY_CANARY),
        ("image/webp", b"RIFF\x0c\x00\x00\x00WEBP"),
        # HEIC / HEIF spoofing (AVIF, MP4, QuickTime, mif1-without-heic, bad ftyp box)
        ("image/heic", _make_ftyp(b"avif", (b"avif", b"mif1", b"miaf"))),
        ("image/heif", _make_ftyp(b"avif", (b"avif", b"mif1", b"miaf"))),
        ("image/heif", _make_ftyp(b"mif1", (b"mif1", b"avif"))),
        ("image/heic", _make_ftyp(b"mif1", (b"mif1", b"miaf"))),  # generic HEIF != HEIC
        ("image/heic", _make_ftyp(b"isom", (b"isom", b"mp42"))),
        ("image/heif", _make_ftyp(b"isom", (b"isom", b"mp42"))),
        ("image/heic", _make_ftyp(b"mp42", (b"mp42", b"heic"))),
        ("image/heif", _make_ftyp(b"qt  ", (b"qt  ",))),
        ("image/heic", _make_ftyp(b"heic", (b"avif",))),
        ("image/heic", _make_ftyp(b"heic", box_size=0)),
        ("image/heic", _make_ftyp(b"heic", box_size=12)),
        ("image/heic", _make_ftyp(b"heic", box_size=18)),
        ("image/heic", _make_ftyp(b"heic", box_size=1024, tail=b"")),
        ("image/heic", _make_ftyp(b"heic", box_size=516, tail=b"x" * 600)),
        ("image/heic", b"\x00\x00\x00\x10notfheic\x00\x00\x00\x00"),
    ],
)
def test_malformed_or_spoofed_magic_bytes_rejected_with_no_row_retained(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    declared_mime: str,
    payload: bytes,
):
    caplog.set_level(logging.DEBUG)
    app, _, db_path = _make_ready_app(tmp_path)

    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()
        resp = client.post(
            INTAKE_URL,
            params={"source": "web", "external_id": EXT_ID_CANARY},
            content=payload,
            headers={"Content-Type": declared_mime},
        )
        _assert_fixed_error_response(
            resp, status_code=415, expected_code="mime_mismatch"
        )

    assert _row_counts(db_path) == (0, 0)
    _assert_no_canary_leak(response=resp, caplog=caplog, db_path=db_path)


@pytest.mark.parametrize(
    "bad_content_type",
    [
        None,
        "",
        "   ",
        "text/plain",
        "text/html",
        "application/octet-stream",
        "application/json",
        "image/gif",
        "image/svg+xml",
        "image/avif",
        "image/tiff",
        "multipart/form-data; boundary=----nm-boundary",
        f"application/x-{MIME_CANARY}",
        "image/png, image/jpeg",
        "image/png;",
        "image/png; broken",
        "image/png; boundary=evil",
        "image/png; a=1; a=2",
        "image/png; " + ("a=1; " * 60),
    ],
)
def test_unsupported_or_malformed_content_type_rejected_before_reading_body(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    bad_content_type: str | None,
):
    caplog.set_level(logging.DEBUG)
    app, _, db_path = _make_ready_app(tmp_path)

    async def run() -> tuple[httpx2.Response, int]:
        yielded = 0

        async def unread_stream() -> AsyncIterator[bytes]:
            nonlocal yielded
            yielded += 1
            yield _minimal_pdf()

        headers: dict[str, str] = {}
        if bad_content_type is not None:
            headers["Content-Type"] = bad_content_type

        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"{INTAKE_URL}?source=web",
                    content=unread_stream(),
                    headers=headers,
                )
        return resp, yielded

    resp, yielded = asyncio.run(run())
    _assert_fixed_error_response(
        resp, status_code=415, expected_code="unsupported_mime"
    )
    assert yielded == 0
    assert _row_counts(db_path) == (0, 0)
    _assert_no_canary_leak(response=resp, caplog=caplog, db_path=db_path)


def test_multipart_form_upload_is_rejected_without_temp_files_or_filename_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    caplog.set_level(logging.DEBUG)

    app, _, db_path = _make_ready_app(tmp_path)
    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()
        resp = client.post(
            INTAKE_URL,
            params={"source": "web"},
            files={"file": (FILENAME_CANARY, _minimal_pdf(), "application/pdf")},
        )
        _assert_fixed_error_response(
            resp, status_code=415, expected_code="unsupported_mime"
        )

    assert _row_counts(db_path) == (0, 0)
    assert list(isolated_tmp.iterdir()) == []
    _assert_no_canary_leak(response=resp, caplog=caplog, db_path=db_path)


def test_duplicate_content_type_and_bad_encoding_and_bad_content_length_rejected(
    tmp_path: Path,
):
    app, _, db_path = _make_ready_app(tmp_path)
    pdf = _minimal_pdf()

    async def raw_asgi_post(
        raw_headers: list[tuple[bytes, bytes]],
        chunks: list[bytes] | None = None,
    ) -> tuple[int, dict[bytes, bytes], bytes, int]:
        sent_chunks = list(chunks) if chunks is not None else [pdf]
        idx = 0
        status = 0
        resp_headers: dict[bytes, bytes] = {}
        body = bytearray()

        async def receive() -> dict[str, Any]:
            nonlocal idx
            if idx < len(sent_chunks):
                chunk = sent_chunks[idx]
                idx += 1
                return {
                    "type": "http.request",
                    "body": chunk,
                    "more_body": idx < len(sent_chunks),
                }
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                resp_headers.update(
                    {k.lower(): v for k, v in message.get("headers", [])}
                )
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": INTAKE_URL,
            "raw_path": INTAKE_URL.encode("ascii"),
            "query_string": b"source=web",
            "headers": [(b"host", b"testserver"), *raw_headers],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8101),
        }
        await app(scope, receive, send)
        return status, resp_headers, bytes(body), idx

    async def run_cases() -> None:
        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()

            # Duplicate Content-Type headers -> 415 unsupported_mime, 0 body reads.
            st, hdrs, raw, reads = await raw_asgi_post(
                [
                    (b"content-type", b"application/pdf"),
                    (b"content-type", b"image/png"),
                ]
            )
            assert st == 415 and hdrs[b"cache-control"] == b"no-store"
            assert b'"unsupported_mime"' in raw and reads == 0

            # Non-identity Content-Encoding -> 415 unsupported_content_encoding, 0 reads.
            st, hdrs, raw, reads = await raw_asgi_post(
                [
                    (b"content-type", b"application/pdf"),
                    (b"content-encoding", b"gzip"),
                ]
            )
            assert st == 415 and hdrs[b"cache-control"] == b"no-store"
            assert b'"unsupported_content_encoding"' in raw and reads == 0

            # Non-chunked Transfer-Encoding -> 415 unsupported_content_encoding, 0 reads.
            st, hdrs, raw, reads = await raw_asgi_post(
                [
                    (b"content-type", b"application/pdf"),
                    (b"transfer-encoding", b"gzip"),
                ]
            )
            assert st == 415 and hdrs[b"cache-control"] == b"no-store"
            assert b'"unsupported_content_encoding"' in raw and reads == 0

            # Conflicting Transfer-Encoding + Content-Length -> 400 invalid_content_length.
            st, hdrs, raw, reads = await raw_asgi_post(
                [
                    (b"content-type", b"application/pdf"),
                    (b"transfer-encoding", b"chunked"),
                    (b"content-length", str(len(pdf)).encode("ascii")),
                ]
            )
            assert st == 400 and hdrs[b"cache-control"] == b"no-store"
            assert b'"invalid_content_length"' in raw and reads == 0

            # Duplicate / negative / non-digit Content-Length -> 400 invalid_content_length.
            for cl_headers in (
                [(b"content-length", b"10"), (b"content-length", b"10")],
                [(b"content-length", b"-1")],
                [(b"content-length", b"+10")],
                [(b"content-length", b"1_000")],
                [(b"content-length", b"abc")],
                [(b"content-length", b"9" * 25)],
            ):
                st, hdrs, raw, reads = await raw_asgi_post(
                    [(b"content-type", b"application/pdf"), *cl_headers]
                )
                assert st == 400 and hdrs[b"cache-control"] == b"no-store"
                assert b'"invalid_content_length"' in raw and reads == 0

            # Forged small Content-Length with larger body -> 400 invalid_content_length.
            st, hdrs, raw, _ = await raw_asgi_post(
                [
                    (b"content-type", b"application/pdf"),
                    (b"content-length", b"10"),
                ],
                chunks=[pdf],
            )
            assert st == 400 and hdrs[b"cache-control"] == b"no-store"
            assert b'"invalid_content_length"' in raw

            # Truncated body shorter than Content-Length -> 400 incomplete_body.
            st, hdrs, raw, _ = await raw_asgi_post(
                [
                    (b"content-type", b"application/pdf"),
                    (b"content-length", str(len(pdf) + 50).encode("ascii")),
                ],
                chunks=[pdf],
            )
            assert st == 400 and hdrs[b"cache-control"] == b"no-store"
            assert b'"incomplete_body"' in raw

            # Explicit identity Content-Encoding succeeds cleanly.
            st, hdrs, _, _ = await raw_asgi_post(
                [
                    (b"content-type", b"application/pdf"),
                    (b"content-encoding", b"identity"),
                    (b"content-length", str(len(pdf)).encode("ascii")),
                ],
                chunks=[pdf],
            )
            assert st == 202 and hdrs[b"cache-control"] == b"no-store"

    asyncio.run(run_cases())
    assert _row_counts(db_path) == (1, 1)


def test_empty_body_fixed_and_chunked_rejected_with_422_empty_document(tmp_path: Path):
    app, _, db_path = _make_ready_app(tmp_path)

    async def run() -> None:
        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                r_fixed = await client.post(
                    f"{INTAKE_URL}?source=web",
                    content=b"",
                    headers={"Content-Type": "application/pdf"},
                )
                _assert_fixed_error_response(
                    r_fixed, status_code=422, expected_code="empty_document"
                )

                async def empty_chunks() -> AsyncIterator[bytes]:
                    if False:
                        yield b""

                r_chunked = await client.post(
                    f"{INTAKE_URL}?source=web",
                    content=empty_chunks(),
                    headers={"Content-Type": "application/pdf"},
                )
                _assert_fixed_error_response(
                    r_chunked, status_code=422, expected_code="empty_document"
                )

    asyncio.run(run())
    assert _row_counts(db_path) == (0, 0)


# ---------------------------------------------------------------------------
# 3. Malformed / hostile query parameter validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_query", "expected_code"),
    [
        ("", "invalid_source_kind"),
        ("external_id=valid-ref-1", "invalid_source_kind"),
        ("source=", "invalid_source_kind"),
        ("source=email", "invalid_source_kind"),
        ("source=WEB", "invalid_source_kind"),
        ("source=%20web%20", "invalid_source_kind"),
        (f"source={QUERY_CANARY}", "invalid_source_kind"),
        ("source=web&source=imessage", "invalid_source_kind"),
        ("source=web&source=web", "invalid_source_kind"),
        ("source=web&external_id=", "invalid_source_ref"),
        ("source=web&external_id=%20%20", "invalid_source_ref"),
        ("source=web&external_id=has+space", "invalid_source_ref"),
        ("source=web&external_id=has%20space", "invalid_source_ref"),
        ("source=web&external_id=has%00null", "invalid_source_ref"),
        ("source=web&external_id=line%0abreak", "invalid_source_ref"),
        ("source=web&external_id=del%7fchar", "invalid_source_ref"),
        ("source=web&external_id=nonascii%c3%a9", "invalid_source_ref"),
        ("source=web&external_id=%ff%fe", "invalid_source_ref"),
        ("source=web&external_id=%ZZ", "invalid_source_ref"),
        ("source=web&external_id=%2", "invalid_source_ref"),
        ("source=web&external_id=double%2520enc", "invalid_source_ref"),
        (
            f"source=web&external_id=<script>{QUERY_CANARY}</script>",
            "invalid_source_ref",
        ),
        (
            "source=web&external_id=" + ("a" * (MAX_EXTERNAL_ID_CHARS + 1)),
            "invalid_source_ref",
        ),
        ("source=web&external_id=id1&external_id=id2", "invalid_source_ref"),
        (f"source=web&filename={FILENAME_CANARY}", "invalid_query"),
        (f"source=web&{QUERY_CANARY}=1", "invalid_query"),
        ("source=web&", "invalid_query"),
        ("&source=web", "invalid_query"),
        ("source=web&&external_id=abc", "invalid_query"),
        ("source=web&external_id", "invalid_query"),
        ("source=web&external_id=a;b", "invalid_source_ref"),
        ("source=web;extra=1", "invalid_source_kind"),
        ("source=web&bad%ZZkey=1", "invalid_query"),
        ("source=web&" + ("k=" + "v" * 2100), "invalid_query"),
    ],
)
def test_malformed_query_parameters_rejected_before_body_read(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    raw_query: str,
    expected_code: str,
):
    caplog.set_level(logging.DEBUG)
    app, _, db_path = _make_ready_app(tmp_path)

    async def run() -> tuple[httpx2.Response, int]:
        yielded = 0

        async def unread_stream() -> AsyncIterator[bytes]:
            nonlocal yielded
            yielded += 1
            yield _minimal_pdf()

        url = f"{INTAKE_URL}?{raw_query}" if raw_query else INTAKE_URL
        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    url,
                    content=unread_stream(),
                    headers={"Content-Type": "application/pdf"},
                )
        return resp, yielded

    resp, yielded = asyncio.run(run())
    _assert_fixed_error_response(resp, status_code=422, expected_code=expected_code)
    assert yielded == 0
    assert _row_counts(db_path) == (0, 0)
    _assert_no_canary_leak(response=resp, caplog=caplog, db_path=db_path)


def test_max_length_external_id_256_chars_is_accepted_and_never_stored_plaintext(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    app, _, db_path = _make_ready_app(tmp_path)
    max_ext_id = "imsg:" + ("X" * (MAX_EXTERNAL_ID_CHARS - 10)) + ":a+b="
    assert len(max_ext_id) == MAX_EXTERNAL_ID_CHARS

    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()
        resp = client.post(
            INTAKE_URL,
            params={"source": "imessage", "external_id": max_ext_id},
            content=_minimal_pdf(),
            headers={"Content-Type": "application/pdf"},
        )
        assert resp.status_code == 202
        assert resp.headers.get("cache-control") == "no-store"

    assert _row_counts(db_path) == (1, 1)
    _assert_no_canary_leak(
        response=resp,
        caplog=caplog,
        db_path=db_path,
        canaries=(BODY_CANARY, max_ext_id),
    )


# ---------------------------------------------------------------------------
# 4. Hard 25 MiB cap (declared Content-Length, chunked streaming, exact boundary)
# ---------------------------------------------------------------------------


def test_oversize_content_length_rejects_413_before_reading_any_chunk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    app, _, db_path = _make_ready_app(tmp_path)

    async def run() -> tuple[httpx2.Response, int]:
        yielded = 0

        async def huge_stream() -> AsyncIterator[bytes]:
            nonlocal yielded
            yielded += 1
            yield b"%PDF-1.4\n"

        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"{INTAKE_URL}?source=web",
                    content=huge_stream(),
                    headers={
                        "Content-Type": "application/pdf",
                        "Content-Length": str(MAX_INTAKE_BYTES + 1),
                    },
                )
        return resp, yielded

    resp, yielded = asyncio.run(run())
    _assert_fixed_error_response(resp, status_code=413, expected_code="file_too_large")
    assert yielded == 0
    assert _row_counts(db_path) == (0, 0)
    assert list(isolated_tmp.iterdir()) == []


def test_oversize_chunked_stream_stops_at_cap_and_retains_no_row_or_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    caplog.set_level(logging.DEBUG)
    app, _, db_path = _make_ready_app(tmp_path)

    chunk_size = 1024 * 1024  # 1 MiB
    assert MAX_INTAKE_BYTES == 25 * chunk_size

    async def run() -> tuple[httpx2.Response, int]:
        yielded = 0

        async def oversize_chunks() -> AsyncIterator[bytes]:
            nonlocal yielded
            header = _minimal_pdf()
            for idx in range(40):
                yielded += 1
                if idx == 0:
                    yield header + b"A" * (chunk_size - len(header))
                else:
                    yield b"A" * chunk_size

        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"{INTAKE_URL}?source=web&external_id={EXT_ID_CANARY}",
                    content=oversize_chunks(),
                    headers={"Content-Type": "application/pdf"},
                )
        return resp, yielded

    resp, yielded = asyncio.run(run())
    _assert_fixed_error_response(resp, status_code=413, expected_code="file_too_large")
    # Stopped on chunk 26 (first chunk that crosses 25 MiB) without reading chunks 27..40.
    assert yielded == 26
    assert _row_counts(db_path) == (0, 0)
    assert list(isolated_tmp.iterdir()) == []
    _assert_no_canary_leak(response=resp, caplog=caplog, db_path=db_path)


def test_exact_25_mib_chunked_pdf_succeeds_and_25_mib_plus_1_fails_413(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    app, _, db_path = _make_ready_app(tmp_path)

    chunk_size = 1024 * 1024
    pdf_prefix = b"%PDF-1.4\n% exact-boundary-test\n"

    async def run() -> None:
        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                # 25 MiB + 1 byte -> 413 file_too_large, 0 rows.
                async def over_by_one() -> AsyncIterator[bytes]:
                    yield pdf_prefix + b"0" * (chunk_size - len(pdf_prefix))
                    for _ in range(24):
                        yield b"0" * chunk_size
                    yield b"X"

                r_over = await client.post(
                    f"{INTAKE_URL}?source=web&external_id=boundary-over",
                    content=over_by_one(),
                    headers={"Content-Type": "application/pdf"},
                )
                _assert_fixed_error_response(
                    r_over, status_code=413, expected_code="file_too_large"
                )
                assert _row_counts(db_path) == (0, 0)

                # Exactly 25 MiB -> 202 processing, decrypts with exact length.
                async def exact_limit() -> AsyncIterator[bytes]:
                    yield pdf_prefix + b"0" * (chunk_size - len(pdf_prefix))
                    for _ in range(24):
                        yield b"0" * chunk_size

                r_exact = await client.post(
                    f"{INTAKE_URL}?source=web&external_id=boundary-exact",
                    content=exact_limit(),
                    headers={"Content-Type": "application/pdf"},
                )
                assert r_exact.status_code == 202
                assert r_exact.headers.get("cache-control") == "no-store"
                doc_id = r_exact.json()["id"]
                assert len(app.state.store.open_original(doc_id)) == MAX_DOCUMENT_BYTES

    asyncio.run(run())
    assert _row_counts(db_path) == (1, 1)
    assert list(isolated_tmp.iterdir()) == []


def test_client_disconnect_mid_stream_retains_no_row_or_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    app, _, db_path = _make_ready_app(tmp_path)

    async def run() -> tuple[int, dict[bytes, bytes], bytes]:
        calls = 0
        status = 0
        resp_headers: dict[bytes, bytes] = {}
        body = bytearray()

        async def disconnecting_receive() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {
                    "type": "http.request",
                    "body": b"%PDF-1.4\n",
                    "more_body": True,
                }
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                resp_headers.update(
                    {k.lower(): v for k, v in message.get("headers", [])}
                )
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": INTAKE_URL,
            "raw_path": INTAKE_URL.encode("ascii"),
            "query_string": b"source=web",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/pdf"),
                (b"transfer-encoding", b"chunked"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8101),
        }
        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            await app(scope, disconnecting_receive, send)
        return status, resp_headers, bytes(body)

    status, resp_headers, raw = asyncio.run(run())
    assert status == 400
    assert resp_headers[b"cache-control"] == b"no-store"
    assert b'"incomplete_body"' in raw
    assert _row_counts(db_path) == (0, 0)
    assert list(isolated_tmp.iterdir()) == []


# ---------------------------------------------------------------------------
# 5. Setup-disabled & key-unavailable reject BEFORE body retention (0 reads, 0 rows)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "expected_code"),
    [
        ("missing_key", "setup_required"),
        ("pre_ack", "setup_required"),
        ("locked_keychain", "key_unavailable"),
        ("unsupported_platform", "key_unavailable"),
        ("wrong_key", "key_unavailable"),
    ],
)
def test_setup_or_key_unavailable_rejects_503_before_reading_body_with_no_row(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    mode: str,
    expected_code: str,
):
    caplog.set_level(logging.DEBUG)
    db_path = tmp_path / f"{mode}.db"

    if mode == "missing_key":
        adapter = InMemoryKeyAdapter()
    elif mode == "pre_ack":
        adapter = InMemoryKeyAdapter.from_seed(b"pre-ack-http-seed")
    elif mode == "locked_keychain":
        adapter = InMemoryKeyAdapter.unavailable("keychain_locked")
    elif mode == "unsupported_platform":
        adapter = UnsupportedPlatformKeyAdapter()
    else:
        # Initialize & ack with one key, then boot app with a different key.
        setup_app = docs_app.create_app(
            key_adapter=InMemoryKeyAdapter.from_seed(b"original-vault-key"),
            db_path=db_path,
        )
        with TestClient(setup_app):
            setup_app.state.store.acknowledge_recovery()
        adapter = InMemoryKeyAdapter.from_seed(b"wrong-vault-key")

    app = docs_app.create_app(key_adapter=adapter, db_path=db_path)

    async def run() -> tuple[httpx2.Response, int]:
        yielded = 0

        async def unread_stream() -> AsyncIterator[bytes]:
            nonlocal yielded
            yielded += 1
            yield _minimal_pdf()

        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client,
        ):
            resp = await client.post(
                f"{INTAKE_URL}?source=imessage&external_id={EXT_ID_CANARY}",
                content=unread_stream(),
                headers={"Content-Type": "application/pdf"},
            )
        return resp, yielded

    resp, yielded = asyncio.run(run())
    _assert_fixed_error_response(resp, status_code=503, expected_code=expected_code)
    assert yielded == 0
    assert _row_counts(db_path) == (0, 0)
    _assert_no_canary_leak(response=resp, caplog=caplog, db_path=db_path)


def test_key_locked_mid_request_before_ingest_fails_closed_503_with_no_row(
    tmp_path: Path,
):
    app, adapter, db_path = _make_ready_app(tmp_path)

    async def run() -> httpx2.Response:
        async def lock_mid_stream() -> AsyncIterator[bytes]:
            yield b"%PDF-1.4\n"
            adapter.set_unavailable("keychain_locked")
            app.state.store.reload_key()
            yield b"% body\n%%EOF\n"

        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                return await client.post(
                    f"{INTAKE_URL}?source=web&external_id=mid-lock-1",
                    content=lock_mid_stream(),
                    headers={"Content-Type": "application/pdf"},
                )

    resp = asyncio.run(run())
    _assert_fixed_error_response(resp, status_code=503, expected_code="key_unavailable")
    assert _row_counts(db_path) == (0, 0)


# ---------------------------------------------------------------------------
# 6. Idempotency via source digest (duplicate same id, channel separation, races)
# ---------------------------------------------------------------------------


def test_duplicate_external_id_returns_same_id_without_duplicate_rows_or_jobs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    app, _, db_path = _make_ready_app(tmp_path)
    pdf_a = _minimal_pdf(b"1.4", b"FIRST-BODY-CANARY")
    pdf_b = _minimal_pdf(b"1.4", b"SECOND-RETRY-BODY")

    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()

        # First intake creates doc + pending job.
        r1 = client.post(
            INTAKE_URL,
            params={"source": "imessage", "external_id": EXT_ID_CANARY},
            content=pdf_a,
            headers={"Content-Type": "application/pdf"},
        )
        assert r1.status_code == 202
        assert r1.headers.get("cache-control") == "no-store"
        doc_id = r1.json()["id"]
        assert r1.json() == {"id": doc_id, "status": "processing"}

        # Duplicate retry with same (source, external_id) returns exact same id.
        r2 = client.post(
            INTAKE_URL,
            params={"source": "imessage", "external_id": EXT_ID_CANARY},
            content=pdf_b,
            headers={"Content-Type": "application/pdf"},
        )
        assert r2.status_code == 202
        assert r2.headers.get("cache-control") == "no-store"
        assert r2.json() == {"id": doc_id, "status": "processing"}
        assert _row_counts(db_path) == (1, 1)
        # First committed original bytes are preserved intact.
        assert app.state.store.open_original(doc_id) == pdf_a

        # Invalid retry with the same external_id still fails validation.
        r_bad = client.post(
            INTAKE_URL,
            params={"source": "imessage", "external_id": EXT_ID_CANARY},
            content=b"<html>not a pdf</html>",
            headers={"Content-Type": "application/pdf"},
        )
        _assert_fixed_error_response(
            r_bad, status_code=415, expected_code="mime_mismatch"
        )
        assert _row_counts(db_path) == (1, 1)

        # Same external_id on a DIFFERENT source creates a separate document.
        r_web = client.post(
            INTAKE_URL,
            params={"source": "web", "external_id": EXT_ID_CANARY},
            content=pdf_a,
            headers={"Content-Type": "application/pdf"},
        )
        assert r_web.status_code == 202
        assert r_web.json()["id"] != doc_id
        assert _row_counts(db_path) == (2, 2)

        # Duplicate web retry returns the web id.
        r_web_dup = client.post(
            INTAKE_URL,
            params={"source": "web", "external_id": EXT_ID_CANARY},
            content=pdf_a,
            headers={"Content-Type": "application/pdf"},
        )
        assert r_web_dup.status_code == 202
        assert r_web_dup.json() == {"id": r_web.json()["id"], "status": "processing"}
        assert _row_counts(db_path) == (2, 2)

        # Omitting external_id twice creates two distinct documents.
        r_no_id_1 = client.post(
            INTAKE_URL,
            params={"source": "web"},
            content=_minimal_png(),
            headers={"Content-Type": "image/png"},
        )
        r_no_id_2 = client.post(
            INTAKE_URL,
            params={"source": "web"},
            content=_minimal_png(),
            headers={"Content-Type": "image/png"},
        )
        assert r_no_id_1.status_code == 202 and r_no_id_2.status_code == 202
        assert r_no_id_1.json()["id"] != r_no_id_2.json()["id"]
        assert _row_counts(db_path) == (4, 4)

        # Duplicate retry after doc already transitioned still returns exact processing receipt.
        app.state.store.update_content(
            doc_id, expected_version=1, state="ready", review_state="none"
        )
        r_after = client.post(
            INTAKE_URL,
            params={"source": "imessage", "external_id": EXT_ID_CANARY},
            content=pdf_a,
            headers={"Content-Type": "application/pdf"},
        )
        assert r_after.status_code == 202
        assert r_after.headers.get("cache-control") == "no-store"
        assert r_after.json() == {"id": doc_id, "status": "processing"}
        summary_after = app.state.store.get_summary(doc_id)
        assert summary_after is not None and summary_after.state == "ready"
        assert _row_counts(db_path) == (4, 4)

    _assert_no_canary_leak(
        caplog=caplog,
        db_path=db_path,
        canaries=(EXT_ID_CANARY, b"FIRST-BODY-CANARY", BODY_CANARY),
    )


@pytest.mark.parametrize(
    ("target_state", "review_state", "error_code"),
    [
        ("ready", "none", None),
        ("needs_review", "pending", None),
        ("failed", "pending", "corrupt_pdf"),
    ],
)
def test_duplicate_intake_always_returns_processing_for_transitioned_documents(
    tmp_path: Path,
    target_state: Any,
    review_state: Any,
    error_code: str | None,
):
    app, _, db_path = _make_ready_app(tmp_path)
    pdf = _minimal_pdf(b"1.4", b"TRANSITIONED-DUP-CANARY")
    ext_id = f"imsg:transitioned:{target_state}"

    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()
        r1 = client.post(
            INTAKE_URL,
            params={"source": "imessage", "external_id": ext_id},
            content=pdf,
            headers={"Content-Type": "application/pdf"},
        )
        assert r1.status_code == 202
        assert r1.headers.get("cache-control") == "no-store"
        doc_id = r1.json()["id"]
        assert r1.json() == {"id": doc_id, "status": "processing"}

        app.state.store.update_content(
            doc_id,
            expected_version=1,
            state=target_state,
            review_state=review_state,
            last_error_code=error_code,
        )

        r_dup = client.post(
            INTAKE_URL,
            params={"source": "imessage", "external_id": ext_id},
            content=_minimal_pdf(b"1.4", b"DUPLICATE-RETRY-BODY"),
            headers={"Content-Type": "application/pdf"},
        )
        assert r_dup.status_code == 202
        assert r_dup.headers.get("cache-control") == "no-store"
        assert r_dup.json() == {"id": doc_id, "status": "processing"}

        summary = app.state.store.get_summary(doc_id)
        assert summary is not None
        assert summary.state == target_state
        assert summary.review_state == review_state
        assert summary.last_error_code == error_code
        assert summary.version == 2
        assert app.state.store.open_original(doc_id) == pdf

    assert _row_counts(db_path) == (1, 1)


def test_concurrent_duplicate_intake_requests_deduplicate_to_single_id(tmp_path: Path):
    app, _, db_path = _make_ready_app(tmp_path)
    pdf = _minimal_pdf()

    async def run() -> list[httpx2.Response]:
        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                return list(
                    await asyncio.gather(
                        *(
                            client.post(
                                f"{INTAKE_URL}?source=imessage&external_id=race-key-1",
                                content=pdf,
                                headers={"Content-Type": "application/pdf"},
                            )
                            for _ in range(6)
                        )
                    )
                )

    responses = asyncio.run(run())
    assert all(r.status_code == 202 for r in responses)
    ids = {r.json()["id"] for r in responses}
    assert len(ids) == 1
    assert _row_counts(db_path) == (1, 1)


# ---------------------------------------------------------------------------
# 7. RequestGuard enforcement, nonblocking event loop, error hygiene, scope
# ---------------------------------------------------------------------------


def test_request_guard_enforces_origin_and_allowed_logins_with_no_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app, _, db_path = _make_ready_app(tmp_path)
    pdf = _minimal_pdf()

    async def run() -> None:
        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                # Cross-origin mutation denied without reading stream.
                yielded = 0

                async def unread() -> AsyncIterator[bytes]:
                    nonlocal yielded
                    yielded += 1
                    yield pdf

                r_origin = await client.post(
                    f"{INTAKE_URL}?source=web",
                    content=unread(),
                    headers={
                        "Content-Type": "application/pdf",
                        "Origin": "https://evil.example",
                        "Host": "testserver",
                    },
                )
                assert r_origin.status_code == 403
                assert r_origin.headers.get("cache-control") == "no-store"
                assert yielded == 0

                # Cross-site Sec-Fetch-Site denied.
                r_site = await client.post(
                    f"{INTAKE_URL}?source=web",
                    content=pdf,
                    headers={
                        "Content-Type": "application/pdf",
                        "Sec-Fetch-Site": "cross-site",
                    },
                )
                assert r_site.status_code == 403
                assert r_site.headers.get("cache-control") == "no-store"

                # Disallowed Tailscale-User-Login denied when NM_ALLOWED_LOGINS set.
                monkeypatch.setenv("NM_ALLOWED_LOGINS", "owner@example.com")
                r_login_bad = await client.post(
                    f"{INTAKE_URL}?source=web",
                    content=pdf,
                    headers={
                        "Content-Type": "application/pdf",
                        "Tailscale-User-Login": "intruder@example.com",
                    },
                )
                assert r_login_bad.status_code == 403
                assert r_login_bad.headers.get("cache-control") == "no-store"
                assert _row_counts(db_path) == (0, 0)

                # Same-origin + allowed login succeeds.
                r_ok = await client.post(
                    f"{INTAKE_URL}?source=web",
                    content=pdf,
                    headers={
                        "Content-Type": "application/pdf",
                        "Origin": "https://testserver",
                        "Host": "testserver",
                        "Sec-Fetch-Site": "same-origin",
                        "Tailscale-User-Login": "owner@example.com",
                    },
                )
                assert r_ok.status_code == 202
                assert r_ok.headers.get("cache-control") == "no-store"

    asyncio.run(run())
    assert _row_counts(db_path) == (1, 1)


def test_event_loop_stays_nonblocking_while_store_ingest_runs_in_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app, _, db_path = _make_ready_app(tmp_path)
    pdf = _minimal_pdf()

    async def run() -> None:
        loop_tid = threading.get_ident()
        ingest_tid: int | None = None
        entered = threading.Event()
        release = threading.Event()

        async with app.router.lifespan_context(app):
            app.state.store.acknowledge_recovery()
            real_ingest = app.state.store.ingest

            def slow_ingest(*args: Any, **kwargs: Any):
                nonlocal ingest_tid
                ingest_tid = threading.get_ident()
                entered.set()
                assert release.wait(timeout=5.0)
                return real_ingest(*args, **kwargs)

            monkeypatch.setattr(app.state.store, "ingest", slow_ingest)

            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                post_task = asyncio.create_task(
                    client.post(
                        f"{INTAKE_URL}?source=web&external_id=nonblock-1",
                        content=pdf,
                        headers={"Content-Type": "application/pdf"},
                    )
                )
                await asyncio.to_thread(entered.wait, 5.0)
                assert entered.is_set()

                # Event loop handles /documents/healthz while ingest is blocked in a thread.
                health_resp = await asyncio.wait_for(
                    client.get("/documents/healthz"), timeout=2.0
                )
                assert health_resp.status_code == 200
                assert health_resp.json() == {"status": "ok", "readiness": "ready"}
                assert health_resp.headers.get("cache-control") == "no-store"

                release.set()
                post_resp = await asyncio.wait_for(post_task, timeout=5.0)
                assert post_resp.status_code == 202
                assert ingest_tid is not None and ingest_tid != loop_tid

    asyncio.run(run())
    assert _row_counts(db_path) == (1, 1)


def test_unexpected_internal_error_and_database_busy_never_leak_raw_exceptions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    app, _, db_path = _make_ready_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.store.acknowledge_recovery()

        def boom(*_args: Any, **_kwargs: Any):
            raise RuntimeError(f"internal failure carrying {EXCEPTION_CANARY}")

        monkeypatch.setattr(app.state.store, "ingest", boom)
        r_500 = client.post(
            INTAKE_URL,
            params={"source": "web", "external_id": EXT_ID_CANARY},
            content=_minimal_pdf(),
            headers={"Content-Type": "application/pdf"},
        )
        _assert_fixed_error_response(
            r_500, status_code=500, expected_code="internal_error"
        )
        service_log_text = (log_dir() / "documents.log").read_text(encoding="utf-8")
        assert "documents: internal_error error_type=RuntimeError" in service_log_text
        _assert_no_canary_leak(response=r_500, caplog=caplog, db_path=db_path)

        def busy(*_args: Any, **_kwargs: Any):
            raise DatabaseBusy("database is busy; retry shortly.")

        monkeypatch.setattr(app.state.store, "ingest", busy)
        r_busy = client.post(
            INTAKE_URL,
            params={"source": "web"},
            content=_minimal_pdf(),
            headers={"Content-Type": "application/pdf"},
        )
        assert r_busy.status_code == 503
        assert r_busy.headers.get("cache-control") == "no-store"
        assert r_busy.headers.get("retry-after") == "1"
        assert r_busy.json()["code"] == "database_busy"

    assert _row_counts(db_path) == (0, 0)


def test_out_of_scope_routes_do_not_exist_and_return_no_store_fixed_errors(
    tmp_path: Path,
):
    app, _, _ = _make_ready_app(tmp_path)
    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()

        r_put = client.put(INTAKE_URL)
        _assert_fixed_error_response(
            r_put, status_code=405, expected_code="method_not_allowed"
        )
        allow = {part.strip() for part in (r_put.headers.get("allow") or "").split(",")}
        assert {"GET", "POST"} <= allow

        r_detail = client.get(f"{INTAKE_URL}/doc_" + "0" * 32)
        _assert_fixed_error_response(
            r_detail, status_code=404, expected_code="document_not_found"
        )

        r_raw = client.get(f"{INTAKE_URL}/doc_" + "0" * 32 + "/raw")
        _assert_fixed_error_response(
            r_raw, status_code=404, expected_code="document_not_found"
        )

        r_hello = client.get("/documents/api/hello")
        _assert_fixed_error_response(
            r_hello, status_code=404, expected_code="not_found"
        )

        for bad_tax_path in (
            "/documents/api/tax",
            "/documents/api/tax/2025/download",
        ):
            r_tax = client.get(bad_tax_path)
            _assert_fixed_error_response(
                r_tax, status_code=404, expected_code="not_found"
            )

        # Trailing slash is not redirected (redirect_slashes=False).
        r_slash = client.post(
            f"{INTAKE_URL}/",
            params={"source": "web"},
            content=_minimal_pdf(),
            headers={"Content-Type": "application/pdf"},
        )
        _assert_fixed_error_response(
            r_slash, status_code=404, expected_code="not_found"
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin ImageIO fixtures")
def test_darwin_imageio_generated_jpeg_png_heic_accepted_over_http(tmp_path: Path):
    import Foundation
    import Quartz

    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(
        None, 4, 4, 8, 16, cs, Quartz.kCGImageAlphaPremultipliedLast
    )
    img = Quartz.CGBitmapContextCreateImage(ctx)

    app, _, db_path = _make_ready_app(tmp_path)
    cases = [
        ("public.jpeg", "image/jpeg"),
        ("public.png", "image/png"),
        ("public.heic", "image/heic"),
    ]
    with TestClient(app) as client:
        app.state.store.acknowledge_recovery()
        for uti, mime in cases:
            buf = Foundation.NSMutableData.data()
            dest = Quartz.CGImageDestinationCreateWithData(buf, uti, 1, None)
            assert dest is not None
            Quartz.CGImageDestinationAddImage(dest, img, None)
            assert Quartz.CGImageDestinationFinalize(dest)
            raw = bytes(buf)

            resp = client.post(
                INTAKE_URL,
                params={"source": "web", "external_id": f"darwin:{uti}"},
                content=raw,
                headers={"Content-Type": mime},
            )
            assert resp.status_code == 202
            assert resp.headers.get("cache-control") == "no-store"
            doc = app.state.store.open_document(resp.json()["id"])
            assert doc.original == raw
            assert doc.summary.mime == mime

    assert _row_counts(db_path) == (3, 3)


def test_intake_helpers_redact_external_id_and_clear_exception_context():
    params = IntakeParams(
        source="imessage",
        external_id=EXT_ID_CANARY,
        mime="application/pdf",
        content_length=128,
    )
    rendered = f"{params!r} {params!s}"
    assert EXT_ID_CANARY not in rendered
    assert "has_external_id=True" in rendered

    # Strict UTF-8 / percent-escape failures raise clean SafeError with zero cause/context.
    with pytest.raises(InvalidIntakeError) as exc_info:
        docs_intake.parse_intake_query(
            f"source=web&external_id={EXT_ID_CANARY}%ff%fe".encode("ascii")
        )
    exc = exc_info.value
    assert isinstance(exc, VaultError) and isinstance(exc, SafeError)
    assert exc.code == "invalid_source_ref"
    assert str(exc) == "invalid_source_ref"
    assert exc.args == ("invalid_source_ref",)
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert EXT_ID_CANARY not in repr(exc)

    # Non-ASCII raw query bytes fail cleanly with cleared cause/context.
    with pytest.raises(InvalidIntakeError) as raw_exc_info:
        docs_intake.parse_intake_query(b"source=web&external_id=\xff\xfe")
    raw_exc = raw_exc_info.value
    assert raw_exc.code == "invalid_query"
    assert raw_exc.__cause__ is None
    assert raw_exc.__context__ is None

    # parse_content_type rejects control chars without leaking canary.
    with pytest.raises(InvalidIntakeError) as ct_exc_info:
        docs_intake.parse_content_type(
            Headers({"content-type": f"application/pdf\x00{MIME_CANARY}"})
        )
    assert ct_exc_info.value.code == "unsupported_mime"
    assert MIME_CANARY not in repr(ct_exc_info.value)

    # Default data_dir isolation check: no files leaked into default NM_DATA_DIR/documents.
    assert not (data_dir() / "documents" / "documents.db").exists()
