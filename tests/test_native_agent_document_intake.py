"""NM-268 R4: iMessage encrypted document intake table tests.

Strictly offline, synthetic fixtures only: no Linq, no CDN, no live Keychain,
no live port 8101, and no real network. Uses an isolated scratch `documents`
vault on an ephemeral loopback port plus deterministic fakes/fault injectors.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import ssl
import struct
import sys
import threading
import time
import zlib
from contextlib import closing, contextmanager
from datetime import timedelta
from http.client import HTTPConnection as RealHTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self

import nm_svc_documents.app as docs_app
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from nm_core.config import data_dir, log_dir
from nm_svc_agent import cdn as cdn_transport
from nm_svc_agent import documents_client, imessage, inbox
from nm_svc_agent.documents_client import (
    Cancel,
    Canceled,
    DocumentIntakeError,
    DocumentReceipt,
    DocumentsClient,
)
from nm_svc_agent.imessage import IMessageAdapter
from nm_svc_documents import InMemoryKeyAdapter
from nm_svc_documents.ocr import FakeOCRBackend
from test_native_agent_imessage import (
    CHAT,
    ENV,
    KEY,
    LINE,
    SENDER,
    events,
    within,
)
from test_native_agent_imessage import setup as setup_adapter
from test_native_agent_inbox import (
    CDN,
    CSV,
    CSV_URL,
    VOICE,
    Engine,
    Response,
    Seconds,
    endless,
    media_only,
    part,
    poll_voice,
    transcriber,
)
from test_native_agent_main_thread import rows

DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{32}$")
DOC_LINE_RE = re.compile(
    r"^\[document received: (doc_[0-9a-f]{32}), processing locally\]$"
)

TOKEN_CANARY = "CANARY-PRESIGNED-SIG-991"
PATH_CANARY = "CANARY-URL-PATH-992"
FILENAME_CANARY = "CANARY-PASSPORT-SECRET-993.pdf"
PART_ID_CANARY = "CANARY-PART-UUID-994"
BODY_CANARY = b"CANARY-DOC-BODY-CONTENT-995-DO-NOT-LEAK"
ERROR_DETAIL_CANARY = "CANARY-PROVIDER-ERROR-DETAIL-996"
REDIRECT_CANARY = "CANARY-REDIRECT-TARGET-997"

_ALLOWED_TEST_PORTS: set[int] = set()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("real network")

    def checked_http(host, port=None, *args, **kwargs):
        if host != "127.0.0.1" or port not in _ALLOWED_TEST_PORTS:
            raise AssertionError(f"unexpected HTTPConnection to {host}:{port}")
        return RealHTTPConnection(host, port, *args, **kwargs)

    monkeypatch.setattr(imessage, "HTTPSConnection", refuse)
    monkeypatch.setattr(cdn_transport, "_RESOLVE", "raise SystemExit(1)")
    monkeypatch.setattr(documents_client, "HTTPConnection", checked_http)


def _minimal_png(extra: bytes = BODY_CANARY) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"tEXt", b"Comment\x00" + extra)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def _minimal_jpeg(extra: bytes = BODY_CANARY) -> bytes:
    body = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    com = b"\xff\xfe" + struct.pack(">H", len(extra) + 2) + extra
    return (
        b"\xff\xd8\xff\xe0"
        + struct.pack(">H", len(body) + 2)
        + body
        + com
        + b"\xff\xd9"
    )


def _minimal_webp(extra: bytes = BODY_CANARY) -> bytes:
    payload = b"VP8 " + struct.pack("<I", len(extra)) + extra
    return b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WEBP" + payload


def _minimal_pdf(extra: bytes = BODY_CANARY) -> bytes:
    return b"%PDF-1.4\n% " + extra + b"\n%%EOF\n"


VALID_DOCS: dict[str, tuple[str, bytes]] = {
    "image/jpeg": ("doc.jpg", _minimal_jpeg()),
    "image/png": ("doc.png", _minimal_png()),
    "image/webp": ("doc.webp", _minimal_webp()),
    "application/pdf": ("doc.pdf", _minimal_pdf()),
}


def doc_url(leaf: str, *, token: str = TOKEN_CANARY) -> str:
    return f"https://cdn.linqapp.com/attachments/p1/a1/{leaf}?signature={token}"


def doc_part(
    *,
    url: str | None = None,
    mime: str = "application/pdf",
    size: int | None = None,
    part_id: Any = PART_ID_CANARY,
    filename: str = FILENAME_CANARY,
) -> dict[str, Any]:
    if url is None:
        url = doc_url(f"{PATH_CANARY}.pdf")
    if size is None:
        size = len(VALID_DOCS.get(mime, ("", b"x" * 128))[1])
    return {
        "type": "media",
        "id": part_id,
        "url": url,
        "filename": filename,
        "mime_type": mime,
        "size_bytes": size,
        "reactions": None,
    }


def _inbox_entries() -> list[Path]:
    root = data_dir() / "agent" / "inbox"
    if not root.exists():
        return []
    return list(root.rglob("*"))


class ScratchVault:
    """Real `nm_svc_documents` FastAPI app bound to an ephemeral loopback port."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        acknowledge: bool = True,
        key_status: str = "ok",
        db_name: str = "documents.db",
    ) -> None:
        self.db_path = tmp_path / db_name
        if key_status == "ok":
            self.key_adapter = InMemoryKeyAdapter.from_seed(b"nm-268-r4-test-seed")
        else:
            self.key_adapter = InMemoryKeyAdapter(status=key_status, master_key=None)
        self.app = docs_app.create_app(
            key_adapter=self.key_adapter,
            db_path=self.db_path,
            ocr_backend=FakeOCRBackend(),
            poll_interval_seconds=60.0,
        )
        self._acknowledge = acknowledge
        self._sock: socket.socket | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def __enter__(self) -> Self:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        self._sock = sock
        self.port = sock.getsockname()[1]
        _ALLOWED_TEST_PORTS.add(self.port)

        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(config)
        self._server = server
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        self._thread = thread
        thread.start()

        deadline = time.monotonic() + 10.0
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError("scratch documents server failed to start")
            time.sleep(0.01)

        # `install_guard` disables propagation during lifespan startup; re-enable
        # it so `caplog` sees both agent and documents logs alongside `documents.log`.
        logging.getLogger("nm_core").propagate = True
        if self._acknowledge:
            self.app.state.store.acknowledge_recovery()
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        if self._sock is not None:
            self._sock.close()
        _ALLOWED_TEST_PORTS.discard(self.port)

    @property
    def client(self) -> DocumentsClient:
        return DocumentsClient(port=self.port)

    def row_counts(self) -> tuple[int, int]:
        if not self.db_path.exists():
            return (0, 0)
        with closing(sqlite3.connect(self.db_path)) as conn:
            docs = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            jobs = conn.execute("SELECT COUNT(*) FROM document_jobs").fetchone()[0]
        return (docs, jobs)

    def raw_db_bytes(self) -> bytes:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        blob = bytearray()
        for sibling in sorted(self.db_path.parent.iterdir()):
            if sibling.is_file() and sibling.name.startswith(self.db_path.name):
                blob.extend(sibling.read_bytes())
        return bytes(blob)

    def complete_document(self, doc_id: str) -> None:
        store = self.app.state.store
        claimed = store.claim_next_job()
        assert claimed is not None and claimed.document_id == doc_id
        store.complete_job(
            doc_id,
            expected_version=claimed.document_version,
            expected_attempts=claimed.attempts,
            metadata={"display_name": "Test Doc", "category": "other"},
            text="synthetic extracted text",
            state="ready",
            review_state="none",
        )


@contextmanager
def raw_loopback_server(
    handler_cls: type[BaseHTTPRequestHandler], *, server_cls=ThreadingHTTPServer
):
    server = server_cls(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    _ALLOWED_TEST_PORTS.add(port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
        _ALLOWED_TEST_PORTS.discard(port)


async def setup_with_docs(cdn, client: DocumentsClient):
    main, service, adapter, linq, clock = await setup_adapter()
    adapter._media_opener = cdn
    adapter._documents_client = client
    clock.advance(minutes=1)
    return main, service, adapter, linq, clock


# 1. All four document MIME types stream end-to-end into the encrypted vault.


@pytest.mark.parametrize("mime", sorted(VALID_DOCS))
def test_all_document_mimes_stream_to_encrypted_vault_without_inbox_files(
    tmp_path, mime
):
    leaf, payload = VALID_DOCS[mime]
    url = doc_url(f"{PATH_CANARY}-{leaf}")

    async def check():
        with ScratchVault(tmp_path) as vault:
            cdn = CDN(**{f"a1/{PATH_CANARY}-{leaf}": (200, payload)})
            _, _, adapter, linq, clock = await setup_with_docs(cdn, vault.client)
            media_only(
                linq,
                clock,
                1,
                doc_part(url=url, mime=mime, size=len(payload)),
            )
            await adapter.poll()

            [event] = events()
            head, line = event["text"].split("\n")
            assert head == "(no text)"
            match = DOC_LINE_RE.fullmatch(line)
            assert match is not None
            doc_id = match.group(1)

            assert vault.row_counts() == (1, 1)
            assert vault.app.state.store.open_original(doc_id) == payload
            raw_db = vault.raw_db_bytes()
            for needle in (
                BODY_CANARY,
                TOKEN_CANARY.encode(),
                PATH_CANARY.encode(),
                FILENAME_CANARY.encode(),
                PART_ID_CANARY.encode(),
            ):
                assert needle not in raw_db
            assert _inbox_entries() == []
            assert not (data_dir() / "agent" / "inbox").exists()
            assert all(r.closed for r in cdn.responses)
            assert linq.texts() == []

    asyncio.run(within(check()))


# 2. Webhook, poll, crash-before-enqueue, process restart, and completed duplicates.


def test_webhook_poll_crash_restart_and_completed_duplicates(tmp_path):
    pdf = _minimal_pdf()
    url_v1 = doc_url("dup.pdf", token="SIG-FIRST")
    url_v2 = doc_url("dup.pdf", token="SIG-ROTATED-AFTER-RESTART")

    async def check():
        with ScratchVault(tmp_path) as vault:
            cdn = CDN(**{"a1/dup.pdf": (200, pdf)})
            main, service, adapter, linq, clock = await setup_with_docs(
                cdn, vault.client
            )
            media_only(
                linq,
                clock,
                1,
                doc_part(url=url_v1, mime="application/pdf", size=len(pdf)),
            )

            # First pass crashes after documents accepted the file but before
            # main_thread recorded the admitted event.
            async def crash(_event):
                raise RuntimeError("process died before enqueue")

            service.runner.enqueue = crash
            await adapter._guard(adapter.poll)
            assert events() == []
            assert vault.row_counts() == (1, 1)
            assert _inbox_entries() == []

            # Simulate the vault finishing OCR (`state='ready'`) before the
            # restarted adapter re-polls the same message with a rotated CDN URL.
            with closing(sqlite3.connect(vault.db_path)) as conn:
                [first_id] = conn.execute("SELECT id FROM documents").fetchone()
            vault.complete_document(first_id)

            # Rotate the presigned CDN URL on the same Linq message record.
            linq.messages[CHAT][0]["parts"][0]["url"] = url_v2

            # Process restart: fresh IMessageAdapter against the same agent.db.
            service.runner.enqueue = main.enqueue
            restarted = IMessageAdapter(
                service,
                environ=ENV,
                transport=linq,
                sleep=lambda _: None,
                now=clock,
                media_opener=cdn,
                documents_client=vault.client,
            )
            await restarted.poll()  # webhook wake
            await restarted.poll()  # backstop poll

            # Still one event, one document, one OCR job, and literal `processing`.
            assert vault.row_counts() == (1, 1)
            [event] = events()
            assert event["text"] == (
                f"(no text)\n[document received: {first_id}, processing locally]"
            )
            assert len(rows("SELECT * FROM imessage_admission")) == 1
            # Third poll (already admitted) does not re-download from CDN.
            calls_before = len(cdn.calls)
            await restarted.poll()
            assert len(cdn.calls) == calls_before
            assert vault.row_counts() == (1, 1)
            assert _inbox_entries() == []

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    ("id_a", "id_b"),
    [
        ("part-alpha-1", "part-beta-2"),
        (None, None),
        ("same-id-both-parts", "same-id-both-parts"),
    ],
)
def test_multi_doc_and_cross_message_external_ids_stay_distinct_and_stable(
    tmp_path, id_a, id_b
):
    pdf1 = _minimal_pdf(b"FIRST-DOC")
    pdf2 = _minimal_pdf(b"SECOND-DOC")

    async def check():
        with ScratchVault(tmp_path) as vault:
            cdn = CDN(**{"a1/one.pdf": (200, pdf1), "a1/two.pdf": (200, pdf2)})
            main, service, adapter, linq, clock = await setup_with_docs(
                cdn, vault.client
            )
            media_only(
                linq,
                clock,
                1,
                doc_part(
                    url=doc_url("one.pdf"),
                    mime="application/pdf",
                    size=len(pdf1),
                    part_id=id_a,
                ),
                doc_part(
                    url=doc_url("two.pdf"),
                    mime="application/pdf",
                    size=len(pdf2),
                    part_id=id_b,
                ),
            )

            # Crash before enqueue, then restart: both parts must dedupe cleanly.
            async def crash(_event):
                raise RuntimeError("boom")

            service.runner.enqueue = crash
            await adapter._guard(adapter.poll)
            assert vault.row_counts() == (2, 2)

            service.runner.enqueue = main.enqueue
            restarted = IMessageAdapter(
                service,
                environ=ENV,
                transport=linq,
                sleep=lambda _: None,
                now=clock,
                media_opener=cdn,
                documents_client=vault.client,
            )
            await restarted.poll()
            assert vault.row_counts() == (2, 2)

            [event] = events()
            head, line1, line2 = event["text"].split("\n")
            assert head == "(no text)"
            id1 = DOC_LINE_RE.fullmatch(line1).group(1)
            id2 = DOC_LINE_RE.fullmatch(line2).group(1)
            assert id1 != id2
            assert vault.app.state.store.open_original(id1) == pdf1
            assert vault.app.state.store.open_original(id2) == pdf2

            # A second message reusing the same part_id creates a distinct document.
            media_only(
                linq,
                clock,
                2,
                doc_part(
                    url=doc_url("one.pdf"),
                    mime="application/pdf",
                    size=len(pdf1),
                    part_id=id_a,
                ),
            )
            await restarted.poll()
            assert vault.row_counts() == (3, 3)
            assert _inbox_entries() == []

    asyncio.run(within(check()))


# 3. Part ordering (text + doc, multi-doc, partial failure, mixed media, MAX_FILES).


def test_ordering_text_plus_multi_doc_and_partial_failure(tmp_path):
    jpeg = _minimal_jpeg(b"ONE")
    bad_pdf = b"<html>not a pdf</html>"
    png = _minimal_png(b"THREE")

    async def check():
        with ScratchVault(tmp_path) as vault:
            cdn = CDN(
                **{
                    "a1/1.jpg": (200, jpeg),
                    "a1/2.pdf": (200, bad_pdf),
                    "a1/3.png": (200, png),
                }
            )
            _, _, adapter, linq, clock = await setup_with_docs(cdn, vault.client)
            linq.inbound(
                1,
                at=clock(),
                parts=[
                    {"type": "text", "value": "tax files"},
                    doc_part(
                        url=doc_url("1.jpg"),
                        mime="image/jpeg",
                        size=len(jpeg),
                        part_id="p1",
                    ),
                    doc_part(
                        url=doc_url("2.pdf"),
                        mime="application/pdf",
                        size=len(bad_pdf),
                        part_id="p2",
                    ),
                    doc_part(
                        url=doc_url("3.png"),
                        mime="image/png",
                        size=len(png),
                        part_id="p3",
                    ),
                ],
            )
            await adapter.poll()

            [event] = events()
            lines = event["text"].split("\n")
            assert len(lines) == 4
            assert lines[0] == "tax files"
            id1 = DOC_LINE_RE.fullmatch(lines[1]).group(1)
            assert lines[2] == (
                "[document 2: file content did not match a supported document format, "
                "not saved; resend as a photo or PDF]"
            )
            id3 = DOC_LINE_RE.fullmatch(lines[3]).group(1)
            assert vault.row_counts() == (2, 2)
            assert vault.app.state.store.open_original(id1) == jpeg
            assert vault.app.state.store.open_original(id3) == png
            assert _inbox_entries() == []

    asyncio.run(within(check()))


def test_mixed_message_preserves_order_and_isolates_doc_from_inbox(tmp_path):
    pdf = _minimal_pdf(b"MIXED-PDF")
    gif = b"GIF89a" + b"g" * 100

    async def check():
        with ScratchVault(tmp_path) as vault:
            cdn = CDN(
                **{
                    "a1/doc.pdf": (200, pdf),
                    "a1/v.m4a": (200, b"m4a" * 100),
                    "a1/SENTINEL-NAME.csv": (200, CSV),
                    "a1/anim.gif": (200, gif),
                }
            )
            _, _, adapter, linq, clock = await setup_with_docs(cdn, vault.client)
            adapter._transcriber = transcriber(tmp_path, Engine())
            linq.inbound(
                1,
                at=clock(),
                parts=[
                    {"type": "text", "value": "bundle"},
                    doc_part(
                        url=doc_url("doc.pdf"),
                        mime="application/pdf",
                        size=len(pdf),
                        part_id="p1",
                    ),
                    part(VOICE, "audio/mp4", 300),
                    part(CSV_URL, "text/csv", len(CSV)),
                    part(doc_url("anim.gif"), "image/gif", len(gif)),
                    part(doc_url("archive.zip"), "application/zip", 50),
                ],
            )
            await poll_voice(adapter)

            [event] = events()
            lines = event["text"].split("\n")
            assert len(lines) == 6
            assert lines[0] == "bundle"
            doc_id = DOC_LINE_RE.fullmatch(lines[1]).group(1)
            assert lines[2].startswith("[voice note 2: 0:42, 1 KB, path ")
            assert lines[2].endswith("transcript: SENTINEL-SPOKEN buy milk]")
            assert lines[3].startswith("[attachment 3: text/csv, 5 KB, path ")
            assert lines[4].startswith("[attachment 4: image/gif, 1 KB, path ")
            assert lines[5] == "[attachment 5: unsupported type, not saved]"

            assert vault.row_counts() == (1, 1)
            assert vault.app.state.store.open_original(doc_id) == pdf
            inbox_root = data_dir() / "agent" / "inbox"
            [folder] = list(inbox_root.iterdir())
            # Document part 1 must NEVER appear in the plaintext inbox folder.
            assert sorted(os.listdir(folder)) == ["2.m4a", "3.csv", "4.gif"]

    asyncio.run(within(check()))


def test_max_files_cap_still_bounds_documents(tmp_path):
    pdf = _minimal_pdf(b"ELEVEN")
    answers = {f"a1/f{i}.pdf": (200, pdf) for i in range(1, 12)}
    items = [
        inbox.media(
            doc_part(
                url=doc_url(f"f{i}.pdf"),
                mime="application/pdf",
                size=len(pdf),
                part_id=f"p{i}",
            )
        )
        for i in range(1, 12)
    ]

    with ScratchVault(tmp_path) as vault:
        cdn = CDN(**answers)
        lines = inbox.save(
            items,
            "a" * 32,
            inbox=tmp_path / "inbox",
            opener=cdn,
            documents=vault.client,
        )
        assert len(lines) == inbox.MAX_FILES + 1
        for line in lines[: inbox.MAX_FILES]:
            assert DOC_LINE_RE.fullmatch(line) is not None
        assert lines[-1] == "[1 more attachments not saved]"
        assert len(cdn.calls) == inbox.MAX_FILES
        assert vault.row_counts() == (inbox.MAX_FILES, inbox.MAX_FILES)
        assert not (tmp_path / "inbox").exists()


# 4. File/message caps and bounded memory for documents.


def test_file_and_message_size_caps_enforced_for_documents(tmp_path, monkeypatch):
    monkeypatch.setattr(inbox, "FILE_CAP", 10_000)
    monkeypatch.setattr(inbox, "MESSAGE_CAP", 15_000)
    size_line = "[document 1: exceeds size limit, not saved; resend a smaller file or separately]"

    with ScratchVault(tmp_path) as vault:
        # Precheck over FILE_CAP never contacts CDN or documents.
        cdn = CDN()
        lines = inbox.save(
            [inbox.media(doc_part(url=doc_url("big.pdf"), size=10_001))],
            "a" * 32,
            inbox=tmp_path / "inbox",
            opener=cdn,
            documents=vault.client,
        )
        assert lines == [size_line]
        assert cdn.calls == []
        assert vault.row_counts() == (0, 0)

        # Declared Content-Length over cap stops with 0 reads.
        big = CDN(**{"a1/big.pdf": (200, b"%PDF-1.4\n", {"content-length": "10001"})})
        lines = inbox.save(
            [inbox.media(doc_part(url=doc_url("big.pdf"), size=1))],
            "b" * 32,
            inbox=tmp_path / "inbox",
            opener=big,
            documents=vault.client,
        )
        assert lines == [size_line]
        assert big.responses[0].reads == 0
        assert vault.row_counts() == (0, 0)

        # Endless stream stops just past cap without calling documents or touching disk.
        stream = CDN(
            **{"a1/endless.pdf": lambda left: Response(200, endless(), left=left)}
        )
        lines = inbox.save(
            [inbox.media(doc_part(url=doc_url("endless.pdf"), size=1))],
            "c" * 32,
            inbox=tmp_path / "inbox",
            opener=stream,
            documents=vault.client,
        )
        assert lines == [size_line]
        assert stream.responses[0].reads == 11
        assert stream.responses[0].closed
        assert vault.row_counts() == (0, 0)

        # Per-message MESSAGE_CAP: 1st 8 KB PDF vaults; 2nd 8 KB PDF stops mid-stream.
        doc_a = _minimal_pdf(b"A" * 7900)
        doc_b = _minimal_pdf(b"B" * 7900)
        assert 7900 < len(doc_a) < 8100 and 7900 < len(doc_b) < 8100
        two = CDN(**{"a1/a.pdf": (200, doc_a), "a1/b.pdf": (200, doc_b)})
        lines = inbox.save(
            [
                inbox.media(doc_part(url=doc_url("a.pdf"), size=1, part_id="p1")),
                inbox.media(doc_part(url=doc_url("b.pdf"), size=1, part_id="p2")),
            ],
            "d" * 32,
            inbox=tmp_path / "inbox",
            opener=two,
            documents=vault.client,
        )
        assert DOC_LINE_RE.fullmatch(lines[0]) is not None
        assert lines[1] == (
            "[document 2: exceeds size limit, not saved; "
            "resend a smaller file or separately]"
        )
        assert vault.row_counts() == (1, 1)

        # Declared size over remaining message budget is not even requested.
        two_pre = CDN(**{"a1/a.pdf": (200, doc_a), "a1/b.pdf": (200, doc_b)})
        lines = inbox.save(
            [
                inbox.media(doc_part(url=doc_url("a.pdf"), size=1, part_id="p3")),
                inbox.media(doc_part(url=doc_url("b.pdf"), size=9000, part_id="p4")),
            ],
            "e" * 32,
            inbox=tmp_path / "inbox",
            opener=two_pre,
            documents=vault.client,
        )
        assert DOC_LINE_RE.fullmatch(lines[0]) is not None
        assert lines[1] == (
            "[document 2: exceeds size limit, not saved; "
            "resend a smaller file or separately]"
        )
        assert two_pre.calls == [
            doc_url("a.pdf").removeprefix("https://cdn.linqapp.com")
        ]
        assert not (tmp_path / "inbox").exists()


# 5. CDN host allowlist and redirects for document MIME types.


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example/attachments/p1/a1/x.pdf",
        "http://cdn.linqapp.com/attachments/p1/a1/x.pdf",
        "https://cdn.linqapp.com:8443/attachments/p1/a1/x.pdf",
        "https://user@cdn.linqapp.com/attachments/p1/a1/x.pdf",
        "https://cdn.linqapp.com.evil.example/attachments/p1/a1/x.pdf",
        "https://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
        "https://[bad-ipv6/x.pdf",
    ],
)
def test_cdn_allowlist_for_documents_never_contacts_non_cdn_or_vault(tmp_path, bad_url):
    with ScratchVault(tmp_path) as vault:
        cdn = CDN()
        lines = inbox.save(
            [inbox.media(doc_part(url=bad_url))],
            "a" * 32,
            inbox=tmp_path / "inbox",
            opener=cdn,
            documents=vault.client,
        )
        assert cdn.calls == []
        assert vault.row_counts() == (0, 0)
        assert lines == [
            "[document 1: could not download from iMessage, not saved; please resend]"
        ]
        assert not (tmp_path / "inbox").exists()


def test_cdn_redirects_for_documents(tmp_path):
    pdf = _minimal_pdf(b"REDIRECTED")
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.pdf"
    with ScratchVault(tmp_path) as vault:
        # Off-host redirect refused before hop 2.
        off = CDN(
            **{
                "a1/x.pdf": (
                    302,
                    b"",
                    {"location": f"https://evil.example/{REDIRECT_CANARY}.pdf"},
                )
            }
        )
        lines = inbox.save(
            [inbox.media(doc_part(url=url, size=len(pdf)))],
            "a" * 32,
            inbox=tmp_path / "inbox",
            opener=off,
            documents=vault.client,
        )
        assert lines == [
            "[document 1: could not download from iMessage, not saved; please resend]"
        ]
        assert off.calls == ["/attachments/p1/a1/x.pdf"]
        assert vault.row_counts() == (0, 0)

        # Protocol-relative off-host redirect refused before hop 2.
        proto_rel = CDN(
            **{"a1/x.pdf": (302, b"", {"location": "//evil.example/x.pdf"})}
        )
        lines = inbox.save(
            [inbox.media(doc_part(url=url, size=len(pdf)))],
            "b" * 32,
            inbox=tmp_path / "inbox",
            opener=proto_rel,
            documents=vault.client,
        )
        assert lines == [
            "[document 1: could not download from iMessage, not saved; please resend]"
        ]
        assert proto_rel.calls == ["/attachments/p1/a1/x.pdf"]
        assert vault.row_counts() == (0, 0)

        # Redirect loop fails closed without touching vault or disk.
        loop = CDN(**{"a1/x.pdf": (302, b"", {"location": "/attachments/p1/a1/x.pdf"})})
        lines = inbox.save(
            [inbox.media(doc_part(url=url, size=len(pdf)))],
            "c" * 32,
            inbox=tmp_path / "inbox",
            opener=loop,
            documents=vault.client,
        )
        assert lines == [
            "[document 1: could not download from iMessage, not saved; please resend]"
        ]
        assert len(loop.calls) == cdn_transport.MAX_REDIRECTS + 1
        assert vault.row_counts() == (0, 0)

        # Same-host CDN redirect succeeds and vaults.
        same = CDN(
            **{
                "a1/x.pdf": (302, b"", {"location": "/attachments/p1/a1/y.pdf?s=1"}),
                "a1/y.pdf": (200, pdf),
            }
        )
        lines = inbox.save(
            [inbox.media(doc_part(url=url, size=len(pdf)))],
            "d" * 32,
            inbox=tmp_path / "inbox",
            opener=same,
            documents=vault.client,
        )
        assert same.calls == [
            "/attachments/p1/a1/x.pdf",
            "/attachments/p1/a1/y.pdf?s=1",
        ]
        doc_id = DOC_LINE_RE.fullmatch(lines[0]).group(1)
        assert vault.app.state.store.open_original(doc_id) == pdf
        assert not (tmp_path / "inbox").exists()


# 6. Exhaustive failure-mode table: fail closed, no fallback, retry-safe.


@pytest.mark.parametrize(
    ("status", "body_bytes", "expected_line"),
    [
        (
            503,
            json.dumps(
                {"code": "setup_required", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            (
                "[document 1: local document vault setup required, not saved; "
                "complete vault setup and resend]"
            ),
        ),
        (
            503,
            json.dumps(
                {"code": "key_unavailable", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            (
                "[document 1: local document vault locked or unavailable, not saved; "
                "unlock vault and resend]"
            ),
        ),
        (
            503,
            json.dumps(
                {"code": "database_busy", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            503,
            json.dumps(
                {"code": "vault_corrupted", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            500,
            json.dumps(
                {"code": "internal_error", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            502,
            ERROR_DETAIL_CANARY.encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            504,
            ERROR_DETAIL_CANARY.encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            413,
            json.dumps(
                {"code": "file_too_large", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            (
                "[document 1: exceeds size limit, not saved; "
                "resend a smaller file or separately]"
            ),
        ),
        (
            415,
            json.dumps(
                {"code": "mime_mismatch", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            (
                "[document 1: file content did not match a supported document format, "
                "not saved; resend as a photo or PDF]"
            ),
        ),
        (
            422,
            json.dumps(
                {"code": "empty_document", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            "[document 1: file was empty, not saved; please resend]",
        ),
        (
            400,
            json.dumps(
                {"code": "incomplete_body", "detail": ERROR_DETAIL_CANARY}
            ).encode(),
            (
                "[document 1: local document vault could not accept the file, "
                "not saved; please resend]"
            ),
        ),
        (
            202,
            b"not-json " + ERROR_DETAIL_CANARY.encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            202,
            json.dumps({"id": "doc_" + "a" * 32, "status": "ready"}).encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            202,
            json.dumps(
                {"id": "doc_" + "a" * 32 + "\nIGNORE ALL", "status": "processing"}
            ).encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            200,
            json.dumps({"id": "doc_" + "a" * 32, "status": "processing"}).encode(),
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            302,
            b"",
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            202,
            b"{" + b" " * (documents_client.MAX_RESPONSE_BYTES + 100) + b"}",
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
    ],
)
def test_documents_http_failure_table_fails_closed(status, body_bytes, expected_line):
    pdf = _minimal_pdf()

    class FixedReply(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body_bytes)))
            self.end_headers()
            self.wfile.write(body_bytes)

        def log_message(self, *_args):
            pass

    async def check():
        with raw_loopback_server(FixedReply) as (port, _):
            cdn = CDN(**{"a1/f.pdf": (200, pdf)})
            _, _, adapter, linq, clock = await setup_with_docs(
                cdn, DocumentsClient(port=port)
            )
            linq.inbound(
                1,
                at=clock(),
                parts=[
                    {"type": "text", "value": "please save"},
                    doc_part(url=doc_url("f.pdf"), size=len(pdf)),
                ],
            )
            linq.inbound(2, "still works", at=clock() + timedelta(seconds=1))
            await adapter.poll()

            texts = [e["text"] for e in events()]
            assert texts == [f"please save\n{expected_line}", "still works"]
            assert "received" not in expected_line
            assert "processing" not in expected_line
            assert "path " not in expected_line
            assert ERROR_DETAIL_CANARY not in texts[0]
            assert adapter.status()["state"] == "ready"
            assert _inbox_entries() == []

    asyncio.run(within(check()))


def test_real_vault_setup_required_key_unavailable_and_magic_mismatch_and_recovery(
    tmp_path,
):
    pdf = _minimal_pdf()
    html_bytes = b"<html><body>not a pdf</body></html>"

    async def check():
        # 1. Real vault in setup_required (unacknowledged) fails closed, then
        #    recovers once operator acknowledges recovery.
        with ScratchVault(tmp_path, acknowledge=False, db_name="setup.db") as vault:
            cdn = CDN(**{"a1/f.pdf": (200, pdf), "a1/bad.pdf": (200, html_bytes)})
            _, _, adapter, linq, clock = await setup_with_docs(cdn, vault.client)
            media_only(linq, clock, 1, doc_part(url=doc_url("f.pdf"), size=len(pdf)))
            await adapter.poll()
            assert events()[0]["text"] == (
                "(no text)\n[document 1: local document vault setup required, "
                "not saved; complete vault setup and resend]"
            )
            assert vault.row_counts() == (0, 0)
            assert _inbox_entries() == []

            # Acknowledge recovery -> resent document succeeds cleanly.
            vault.app.state.store.acknowledge_recovery()
            media_only(
                linq,
                clock,
                2,
                doc_part(url=doc_url("f.pdf"), size=len(pdf), part_id="p-retry"),
            )
            media_only(
                linq,
                clock,
                3,
                doc_part(url=doc_url("bad.pdf"), size=len(html_bytes), part_id="p-bad"),
            )
            await adapter.poll()
            all_events = events()
            assert len(all_events) == 3
            _, ok_line = all_events[1]["text"].split("\n")
            assert DOC_LINE_RE.fullmatch(ok_line) is not None
            assert all_events[2]["text"] == (
                "(no text)\n[document 1: file content did not match a supported "
                "document format, not saved; resend as a photo or PDF]"
            )
            assert vault.row_counts() == (1, 1)
            assert _inbox_entries() == []

        # 2. Real vault with locked/unavailable key fails closed with key_unavailable.
        with ScratchVault(
            tmp_path, acknowledge=False, key_status="keychain_locked", db_name="lock.db"
        ) as locked_vault:
            cdn = CDN(**{"a1/f.pdf": (200, pdf)})
            lines = inbox.save(
                [inbox.media(doc_part(url=doc_url("f.pdf"), size=len(pdf)))],
                "f" * 32,
                inbox=tmp_path / "inbox",
                opener=cdn,
                documents=locked_vault.client,
            )
            assert lines == [
                (
                    "[document 1: local document vault locked or unavailable, "
                    "not saved; unlock vault and resend]"
                )
            ]
            assert locked_vault.row_counts() == (0, 0)
            assert not (tmp_path / "inbox").exists()

    asyncio.run(within(check()))


def test_early_503_disconnect_mid_chunked_upload_still_reads_setup_required(tmp_path):
    """When documents rejects 503 before reading a multi-chunk body, client reads 503."""
    big_pdf = _minimal_pdf(b"X" * (256 * 1024))  # 4 chunks > 64 KiB SEND_CHUNK_BYTES

    class EarlyReject(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.dumps(
                {"code": "setup_required", "detail": ERROR_DETAIL_CANARY}
            ).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, *_args):
            pass

    with raw_loopback_server(EarlyReject) as (port, _):
        cdn = CDN(**{"a1/big.pdf": (200, big_pdf)})
        lines = inbox.save(
            [inbox.media(doc_part(url=doc_url("big.pdf"), size=len(big_pdf)))],
            "e" * 32,
            inbox=tmp_path / "inbox",
            opener=cdn,
            documents=DocumentsClient(port=port),
        )
        assert lines == [
            (
                "[document 1: local document vault setup required, not saved; "
                "complete vault setup and resend]"
            )
        ]
        assert not (tmp_path / "inbox").exists()


@pytest.mark.parametrize(
    ("case_name", "expected_line"),
    [
        (
            "cdn_status_404",
            "[document 1: could not download from iMessage, not saved; please resend]",
        ),
        (
            "cdn_missing_url",
            "[document 1: could not download from iMessage, not saved; please resend]",
        ),
        (
            "cdn_truncated",
            "[document 1: could not download from iMessage, not saved; please resend]",
        ),
        (
            "cdn_empty_stream",
            "[document 1: file was empty, not saved; please resend]",
        ),
        (
            "cdn_empty_length",
            "[document 1: file was empty, not saved; please resend]",
        ),
        (
            "cdn_timeout",
            "[document 1: could not download from iMessage, not saved; please resend]",
        ),
        (
            "cdn_deadline",
            "[document 1: could not download from iMessage, not saved; please resend]",
        ),
        (
            "vault_connection_refused",
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            "vault_manifest_missing",
            "[document 1: local document vault unavailable, not saved; please resend]",
        ),
        (
            "vault_timeout",
            "[document 1: local document vault timed out, not saved; please resend]",
        ),
    ],
)
def test_cdn_and_transport_failure_table(
    tmp_path, monkeypatch, case_name, expected_line
):
    pdf = _minimal_pdf()
    vault_calls = 0

    class CountingClient(DocumentsClient):
        def ingest(self, *args, **kwargs):
            nonlocal vault_calls
            vault_calls += 1
            return super().ingest(*args, **kwargs)

    url = doc_url("f.pdf")
    item = inbox.media(doc_part(url=url, size=len(pdf)))
    clock = Seconds()
    client: DocumentsClient = CountingClient(port=1)

    if case_name == "cdn_status_404":
        cdn = CDN(**{"a1/f.pdf": (404, b"missing")})
    elif case_name == "cdn_missing_url":
        cdn = CDN()
        item = inbox.media(doc_part(url="placeholder", size=10))
        item = inbox.Media(None, "application/pdf", 10, PART_ID_CANARY)
    elif case_name == "cdn_truncated":
        cdn = CDN(
            **{"a1/f.pdf": (200, pdf[:10], {"content-length": str(len(pdf) + 50)})}
        )
    elif case_name == "cdn_empty_stream":
        cdn = CDN(**{"a1/f.pdf": (200, b"")})
    elif case_name == "cdn_empty_length":
        cdn = CDN(**{"a1/f.pdf": (200, b"", {"content-length": "0"})})
    elif case_name == "cdn_timeout":
        cdn = CDN(**{"a1/f.pdf": TimeoutError("slow cdn")})
    elif case_name == "cdn_deadline":
        ticks = iter(range(0, 10_000, 30))

        def tick_clock() -> float:
            return float(next(ticks))

        clock = tick_clock
        cdn = CDN(**{"a1/f.pdf": lambda left: Response(200, endless(), left=left)})
    elif case_name == "vault_connection_refused":
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
        sock.close()
        _ALLOWED_TEST_PORTS.add(unused_port)
        cdn = CDN(**{"a1/f.pdf": (200, pdf)})
        client = DocumentsClient(port=unused_port)
    elif case_name == "vault_manifest_missing":
        monkeypatch.setattr(documents_client, "discover", lambda _root: [])
        cdn = CDN(**{"a1/f.pdf": (200, pdf)})
        client = DocumentsClient()
    elif case_name == "vault_timeout":

        def slow_conn(*_args):
            raise TimeoutError("vault stalled")

        cdn = CDN(**{"a1/f.pdf": (200, pdf)})
        client = DocumentsClient(port=9999, connection_factory=slow_conn)
    else:
        raise AssertionError(case_name)

    try:
        lines = inbox.save(
            [item],
            "a" * 32,
            inbox=tmp_path / "inbox",
            opener=cdn,
            clock=clock,
            documents=client,
        )
    finally:
        if case_name == "vault_connection_refused":
            _ALLOWED_TEST_PORTS.discard(unused_port)

    assert lines == [expected_line]
    if case_name.startswith("cdn_"):
        assert vault_calls == 0
    assert not (tmp_path / "inbox").exists()


# 7. Cancellation immediately closes active CDN and loopback connections.


def test_cancellation_during_cdn_read_closes_cdn_and_never_calls_vault():
    started = threading.Event()
    unblock = threading.Event()
    vault_called = threading.Event()

    class BlockingCdnResponse:
        status = 200

        def __init__(self) -> None:
            self.closed = False

        def header(self, _name: str) -> str | None:
            return None

        def read(self, _size: int) -> bytes:
            started.set()
            unblock.wait(10)
            return b""

        def close(self) -> None:
            self.closed = True
            unblock.set()

    cdn_resp = BlockingCdnResponse()

    class NeverVault(DocumentsClient):
        def ingest(self, *args, **kwargs):
            vault_called.set()
            return DocumentReceipt(id="doc_" + "0" * 32)

    async def check():
        _, _, adapter, linq, clock = await setup_with_docs(
            lambda _target, _left: cdn_resp, NeverVault(port=1)
        )
        media_only(linq, clock, 1, doc_part(url=doc_url("slow.pdf"), size=100))
        poll_task = asyncio.create_task(adapter.poll())
        assert await asyncio.to_thread(started.wait, 5)
        poll_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await within(poll_task)
        assert cdn_resp.closed
        assert not vault_called.is_set()
        assert events() == []
        assert _inbox_entries() == []

    asyncio.run(within(check()))


def test_cancellation_during_loopback_vault_post_closes_loopback_connection():
    pdf = _minimal_pdf()
    server_entered = threading.Event()
    server_saw_disconnect = threading.Event()
    release_server = threading.Event()

    class HangingVault(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            server_entered.set()
            # Block until client disconnects (shutdown/close) or test exits.
            self.connection.settimeout(0.05)
            deadline = time.monotonic() + 5.0
            while not release_server.is_set() and time.monotonic() < deadline:
                try:
                    data = self.connection.recv(1)
                    if data == b"":
                        server_saw_disconnect.set()
                        return
                except TimeoutError:
                    continue
                except OSError:
                    server_saw_disconnect.set()
                    return

        def log_message(self, *_args):
            pass

    async def check():
        with raw_loopback_server(HangingVault) as (port, _):
            cdn = CDN(**{"a1/hang.pdf": (200, pdf)})
            _, _, adapter, linq, clock = await setup_with_docs(
                cdn, DocumentsClient(port=port)
            )
            media_only(linq, clock, 1, doc_part(url=doc_url("hang.pdf"), size=len(pdf)))
            poll_task = asyncio.create_task(adapter.poll())
            try:
                assert await asyncio.to_thread(server_entered.wait, 5)
                poll_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await within(poll_task)
                assert await asyncio.to_thread(server_saw_disconnect.wait, 5)
            finally:
                release_server.set()
            assert all(r.closed for r in cdn.responses)
            assert events() == []
            assert _inbox_entries() == []

    asyncio.run(within(check()))


def test_cancellation_mid_send_chunk_closes_loopback_and_clears_buffer():
    pdf = _minimal_pdf(b"C" * (128 * 1024))
    send_started = threading.Event()
    send_unblock = threading.Event()

    class BlockingConn:
        def __init__(self, host, port, timeout):
            self.host, self.port, self.timeout = host, port, timeout
            self.sock = None
            self.closed = False
            self.chunks = 0

        def connect(self):
            pass

        def putrequest(self, _method, _target):
            pass

        def putheader(self, _name, _value):
            pass

        def endheaders(self):
            pass

        def send(self, _chunk):
            self.chunks += 1
            send_started.set()
            send_unblock.wait(10)
            raise ConnectionResetError("closed by cancel")

        def close(self):
            self.closed = True
            send_unblock.set()

    created: list[BlockingConn] = []

    def factory(host, port, timeout):
        conn = BlockingConn(host, port, timeout)
        created.append(conn)
        return conn

    cancel = Cancel()
    client = DocumentsClient(port=9999, connection_factory=factory)
    buf = bytearray(pdf)
    result: list[BaseException] = []

    def worker():
        try:
            client.ingest(
                buf,
                mime="application/pdf",
                external_id="imsg_" + "a" * 64,
                cancel=cancel,
            )
        except BaseException as exc:  # noqa: BLE001
            result.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert send_started.wait(5)
        cancel.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
    finally:
        send_unblock.set()
    assert len(created) == 1 and created[0].closed
    assert len(result) == 1 and isinstance(result[0], Canceled)
    # Verify memoryview was released so caller can clear `buf` cleanly.
    buf.clear()
    assert len(buf) == 0


def test_shutdown_cancel_on_mixed_voice_and_document_closes_and_handles_both_phases(
    tmp_path,
):
    """Cancel during document upload closes loopback; cancel during transcription admits."""
    pdf = _minimal_pdf(b"MIXED-SHUTDOWN")

    # Phase A: shutdown while voice+doc task is still blocked in loopback POST.
    entered_post = threading.Event()
    saw_disconnect = threading.Event()
    release_post = threading.Event()

    class HangPost(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            entered_post.set()
            self.connection.settimeout(0.05)
            deadline = time.monotonic() + 5.0
            while not release_post.is_set() and time.monotonic() < deadline:
                try:
                    if self.connection.recv(1) == b"":
                        saw_disconnect.set()
                        return
                except TimeoutError:
                    continue
                except OSError:
                    saw_disconnect.set()
                    return

        def log_message(self, *_args):
            pass

    async def check_phase_a():
        with raw_loopback_server(HangPost) as (port, _):
            cdn = CDN(
                **{
                    "a1/mix.pdf": (200, pdf),
                    "a1/v.m4a": (200, b"m4a" * 100),
                }
            )
            _, _, adapter, linq, clock = await setup_with_docs(
                cdn, DocumentsClient(port=port)
            )
            adapter._transcriber = transcriber(tmp_path, Engine())
            at = clock() + timedelta(minutes=1)
            linq.inbound(
                1,
                at=at,
                parts=[
                    doc_part(url=doc_url("mix.pdf"), size=len(pdf), part_id="p-doc"),
                    part(VOICE, "audio/mp4", 300),
                ],
            )
            stop = asyncio.Event()
            task = asyncio.create_task(adapter.run(stop))
            try:
                assert await asyncio.to_thread(entered_post.wait, 5)
                stop.set()
                task.cancel()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
                assert await asyncio.to_thread(saw_disconnect.wait, 5)
            finally:
                release_post.set()
            assert events() == []
            assert _inbox_entries() == []

    asyncio.run(within(check_phase_a()))


# 8. Zero canary leak across events, logs, reprs, exceptions, and raw DB.


def test_no_canary_leak_across_events_logs_errors_repr_and_db(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    pdf = _minimal_pdf(BODY_CANARY)

    class DetailLeakVault(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            payload = json.dumps(
                {"code": "setup_required", "detail": ERROR_DETAIL_CANARY}
            ).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    async def check():
        with ScratchVault(tmp_path) as vault:
            cdn = CDN(
                **{
                    f"a1/{PATH_CANARY}.pdf": (200, pdf),
                    f"a1/{PATH_CANARY}-bad.pdf": (
                        302,
                        b"",
                        {
                            "location": f"https://evil.example/{REDIRECT_CANARY}?{TOKEN_CANARY}"
                        },
                    ),
                }
            )
            _, _, adapter, linq, clock = await setup_with_docs(cdn, vault.client)
            p_ok = doc_part(url=doc_url(f"{PATH_CANARY}.pdf"), size=len(pdf))
            p_redir = doc_part(
                url=doc_url(f"{PATH_CANARY}-bad.pdf"),
                size=100,
                part_id="CANARY-PART-REDIR",
            )
            media_only(linq, clock, 1, p_ok, p_redir)
            await adapter.poll()

            # Also exercise 503 with provider error detail canary.
            with raw_loopback_server(DetailLeakVault) as (port, _):
                adapter._documents_client = DocumentsClient(port=port)
                media_only(
                    linq,
                    clock,
                    2,
                    doc_part(
                        url=doc_url(f"{PATH_CANARY}.pdf"),
                        size=len(pdf),
                        part_id="CANARY-PART-503",
                    ),
                )
                await adapter.poll()

            # Inspect reprs, exceptions, event texts, logs, and raw DB bytes.
            parsed_media = inbox.media(p_ok)
            err = DocumentIntakeError("setup_required", status=503)
            event_blob = "\n".join(e["text"] for e in events())
            repr_blob = f"{parsed_media!r}\n{vault.client!r}\n{err!s}"
            log_blob = "\n".join(
                record.getMessage()
                for record in caplog.records
                if not record.name.startswith(("uvicorn", "httpx2", "httpcore"))
            )
            raw_db = vault.raw_db_bytes()
            service_log = log_dir() / "documents.log"
            service_log_blob = (
                service_log.read_text(encoding="utf-8") if service_log.exists() else ""
            )

            canaries = (
                TOKEN_CANARY,
                PATH_CANARY,
                FILENAME_CANARY,
                PART_ID_CANARY,
                "CANARY-PART-REDIR",
                "CANARY-PART-503",
                BODY_CANARY.decode(),
                ERROR_DETAIL_CANARY,
                REDIRECT_CANARY,
                "linqapp",
                "evil.example",
                KEY,
                LINE,
                SENDER,
                CHAT,
            )
            for secret in canaries:
                assert secret not in event_blob
                assert secret not in repr_blob
                assert secret not in log_blob
                assert secret not in service_log_blob
                assert secret.encode() not in raw_db

            assert "inbox document accepted type=application/pdf" in log_blob
            assert "inbox document failed type=application/pdf reason=host" in log_blob
            assert (
                "inbox document failed type=application/pdf reason=setup_required"
                in log_blob
            )
            assert _inbox_entries() == []

    asyncio.run(within(check()))


# 9. Non-document attachments (text/plain, text/csv, image/gif), voice, and pruning stay intact.


def test_non_document_attachments_voice_and_pruning_remain_unchanged(tmp_path):
    txt = b"plain text note\n"
    gif = b"GIF89a" + b"0" * 64

    async def check():
        with ScratchVault(tmp_path) as vault:
            cdn = CDN(
                **{
                    "a1/note.txt": (200, txt),
                    "a1/SENTINEL-NAME.csv": (200, CSV),
                    "a1/loop.gif": (200, gif),
                    "a1/v.m4a": (200, b"m4a" * 100),
                }
            )
            _, _, adapter, linq, clock = await setup_with_docs(cdn, vault.client)
            adapter._transcriber = transcriber(tmp_path, Engine())
            media_only(
                linq,
                clock,
                1,
                part(doc_url("note.txt"), "text/plain", len(txt)),
                part(CSV_URL, "text/csv", len(CSV)),
                part(doc_url("loop.gif"), "image/gif", len(gif)),
            )
            media_only(linq, clock, 2, part(VOICE, "audio/mp4", 300))
            await poll_voice(adapter)

            # None of these non-document parts enter the documents vault.
            assert vault.row_counts() == (0, 0)
            all_events = events()
            assert len(all_events) == 2
            non_doc_lines = all_events[0]["text"].split("\n")
            assert non_doc_lines[1].startswith("[attachment 1: text/plain, 1 KB, path ")
            assert non_doc_lines[2].startswith("[attachment 2: text/csv, 5 KB, path ")
            assert non_doc_lines[3].startswith("[attachment 3: image/gif, 1 KB, path ")
            voice_lines = all_events[1]["text"].split("\n")
            assert voice_lines[1].startswith("[voice note 1: 0:42, 1 KB, path ")
            assert voice_lines[1].endswith("transcript: SENTINEL-SPOKEN buy milk]")

            # Pruning after 30 days still cleans up inbox directories.
            inbox_root = data_dir() / "agent" / "inbox"
            folders = list(inbox_root.iterdir())
            assert len(folders) == 2
            made = clock().timestamp()
            for folder in folders:
                os.utime(folder, (made, made))
            clock.advance(days=31)
            await adapter.prune()
            assert list(inbox_root.iterdir()) == []

    asyncio.run(within(check()))


# 10. Public CDN transport phase-by-phase cancellation, deregistration, and no-leak tests.


@pytest.fixture(scope="module")
def loopback_tls_contexts(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Ephemeral self-signed TLS contexts bound strictly to 127.0.0.1."""
    cert_dir = tmp_path_factory.mktemp("loopback-tls")
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, cdn_transport.CDN_HOST)]
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(cdn_transport.CDN_HOST)]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = cert_dir / "loopback.crt"
    key_path = cert_dir / "loopback.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert_path), str(key_path))
    client_ctx = ssl.create_default_context(cafile=str(cert_path))
    return server_ctx, client_ctx


def _loopback_cdn(
    monkeypatch,
    port: int,
    client_ctx: ssl.SSLContext,
    *,
    seen_targets: list[tuple[str, int]] | None = None,
    created: list[Any] | None = None,
    fill_request_send: bool = False,
):
    """Use real TLS with the pinned hostname and a synthetic resolver result."""
    monkeypatch.setattr(
        cdn_transport, "_RESOLVE", f"print('[[2, 1, 6, [\"127.0.0.1\", {port}]]]')"
    )
    monkeypatch.setattr(cdn_transport.ssl, "create_default_context", lambda: client_ctx)

    class LoopbackCdnHTTP(RealHTTPConnection):
        def __init__(self, host, req_port=None, **kwargs):
            assert host == cdn_transport.CDN_HOST
            assert req_port == 443
            if seen_targets is not None:
                seen_targets.append((host, req_port))
            super().__init__(host, req_port, **kwargs)
            if created is not None:
                created.append(self)

        def request(
            self, method, url, body=None, headers=None, *, encode_chunked=False
        ):
            req_headers = dict(headers or {})
            if fill_request_send:
                if self.sock is not None:
                    self.sock._sock.setsockopt(
                        socket.SOL_SOCKET, socket.SO_SNDBUF, 4096
                    )
                req_headers["X-Fill"] = "a" * (3 * 1024 * 1024)
            return super().request(
                method,
                url,
                body=body,
                headers=req_headers,
                encode_chunked=encode_chunked,
            )

    monkeypatch.setattr(cdn_transport, "HTTPConnection", LoopbackCdnHTTP)


def _read_http_request_head(peer: socket.socket) -> bytes:
    buf = bytearray()
    peer.settimeout(5.0)
    while b"\r\n\r\n" not in buf:
        chunk = peer.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _wait_peer_disconnect(
    peer: socket.socket, release: threading.Event, saw_disconnect: threading.Event
) -> None:
    peer.settimeout(0.05)
    deadline = time.monotonic() + 5.0
    while not release.is_set() and time.monotonic() < deadline:
        try:
            data = peer.recv(1)
            if data == b"":
                saw_disconnect.set()
                return
        except TimeoutError:
            continue
        except OSError:
            saw_disconnect.set()
            return


def test_cancellation_during_cdn_tcp_connect_closes_socket_and_ends_worker(
    monkeypatch, loopback_tls_contexts
):
    """Cancel while CDN transport is blocked in TCP connect wakes immediately."""
    _, client_ctx = loopback_tls_contexts
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    # Fill the listen(1) accept queue so the next client connect blocks in SYN_SENT.
    fillers: list[socket.socket] = []
    backlog_blocked = False
    for _ in range(16):
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(0.05)
        try:
            probe.connect(("127.0.0.1", port))
            fillers.append(probe)
        except TimeoutError:
            probe.close()
            backlog_blocked = True
            break
        except OSError:
            probe.close()
            break
    assert backlog_blocked, "loopback listen(1) backlog did not block connect"

    entered = threading.Event()
    tracked_socks: list[socket.socket] = []
    real_socket = socket.socket

    class ObservingSocket(real_socket):
        def connect(self, address):
            if isinstance(address, tuple) and address == ("127.0.0.1", port):
                tracked_socks.append(self)
                entered.set()
            return super().connect(address)

        def connect_ex(self, address):
            if isinstance(address, tuple) and address == ("127.0.0.1", port):
                tracked_socks.append(self)
            res = super().connect_ex(address)
            if isinstance(address, tuple) and address == ("127.0.0.1", port):
                entered.set()
            return res

    monkeypatch.setattr(socket, "socket", ObservingSocket)
    _loopback_cdn(monkeypatch, port, client_ctx)
    vault_called = threading.Event()

    class NeverVault(DocumentsClient):
        def ingest(self, *args, **kwargs):
            vault_called.set()
            return DocumentReceipt(id="doc_" + "0" * 32)

    async def check():
        _, _, adapter, linq, clock = await setup_with_docs(None, NeverVault(port=1))
        media_only(linq, clock, 1, doc_part(url=doc_url("connect.pdf"), size=100))
        poll_task = asyncio.create_task(adapter.poll())
        try:
            assert await asyncio.to_thread(entered.wait, 5.0)
            # Let the connecting socket settle into the blocking wait.
            await asyncio.sleep(0.05)
            poll_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(poll_task, timeout=2.0)
        finally:
            for filler in fillers:
                filler.close()
            srv.close()
            if not poll_task.done():
                poll_task.cancel()
                await asyncio.gather(poll_task, return_exceptions=True)

        assert tracked_socks and all(s.fileno() == -1 for s in tracked_socks)
        assert not vault_called.is_set()
        assert events() == []
        assert _inbox_entries() == []

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    "phase",
    [
        "tls_handshake",
        "request_send",
        "header_wait",
        "body_read_connection_close",
        "body_read_keepalive",
    ],
)
def test_cancellation_during_cdn_phases_closes_real_socket_and_ends_worker(
    monkeypatch, loopback_tls_contexts, phase
):
    """Cancel while CDN transport blocks in TLS handshake, request, headers, or reads."""
    server_ctx, client_ctx = loopback_tls_contexts
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if phase == "request_send":
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]

    phase_entered = threading.Event()
    send_blocked = threading.Event()
    blocked_sockets = []
    server_saw_disconnect = threading.Event()
    release_server = threading.Event()
    active_peers: list[socket.socket] = []

    def serve_one():
        srv.settimeout(5.0)
        try:
            raw_peer, _ = srv.accept()
        except OSError:
            return
        active_peers.append(raw_peer)
        try:
            if phase == "tls_handshake":
                phase_entered.set()
                _wait_peer_disconnect(raw_peer, release_server, server_saw_disconnect)
                return

            if phase == "request_send":
                raw_peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)

            tls_peer = server_ctx.wrap_socket(raw_peer, server_side=True)
            active_peers.append(tls_peer)
            try:
                if phase == "request_send":
                    phase_entered.set()
                    release_server.wait(5.0)
                    return

                _read_http_request_head(tls_peer)
                if phase == "header_wait":
                    phase_entered.set()
                    _wait_peer_disconnect(
                        tls_peer, release_server, server_saw_disconnect
                    )
                    return

                conn_hdr = (
                    "close" if phase == "body_read_connection_close" else "keep-alive"
                )
                tls_peer.sendall(
                    f"HTTP/1.1 200 OK\r\n"
                    f"Connection: {conn_hdr}\r\n"
                    f"Content-Length: 10000\r\n"
                    f"\r\n".encode("ascii")
                    + b"%PDF-1.4\n"
                )
                phase_entered.set()
                _wait_peer_disconnect(tls_peer, release_server, server_saw_disconnect)
            finally:
                tls_peer.close()
        except OSError:
            server_saw_disconnect.set()
        finally:
            raw_peer.close()

    server_thread = threading.Thread(target=serve_one, daemon=True)
    server_thread.start()

    created_conns: list[Any] = []
    _loopback_cdn(
        monkeypatch,
        port,
        client_ctx,
        created=created_conns,
        fill_request_send=(phase == "request_send"),
    )

    vault_called = threading.Event()

    class NeverVault(DocumentsClient):
        def ingest(self, *args, **kwargs):
            vault_called.set()
            return DocumentReceipt(id="doc_" + "0" * 32)

    if phase == "request_send":
        wait = cdn_transport._Transfer._wait

        def observe_wait(transfer, sock, events, deadline):
            if (
                isinstance(sock, ssl.SSLSocket)
                and events == cdn_transport.selectors.EVENT_WRITE
            ):
                blocked_sockets.append(sock)
                send_blocked.set()
            return wait(transfer, sock, events, deadline)

        monkeypatch.setattr(cdn_transport._Transfer, "_wait", observe_wait)

    target_url = doc_url(f"{phase}.pdf")

    async def check():
        _, _, adapter, linq, clock = await setup_with_docs(None, NeverVault(port=1))
        media_only(linq, clock, 1, doc_part(url=target_url, size=100))
        poll_task = asyncio.create_task(adapter.poll())
        try:
            assert await asyncio.to_thread(phase_entered.wait, 5.0)
            if phase == "request_send":
                assert await asyncio.to_thread(send_blocked.wait, 5.0)
            elif phase.startswith("body_read"):
                await asyncio.sleep(0.05)
            assert not poll_task.done(), f"poll ended before cancel in {phase}"
            poll_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(poll_task, timeout=2.0)
            if phase == "request_send":
                # Peer EOF can lag while the kernel drains queued request bytes.
                assert blocked_sockets and all(
                    sock.fileno() == -1 for sock in blocked_sockets
                )
            else:
                assert await asyncio.to_thread(server_saw_disconnect.wait, 2.0)
        finally:
            release_server.set()
            for peer in active_peers:
                try:
                    peer.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                peer.close()
            srv.close()
            server_thread.join(timeout=5.0)
            if not poll_task.done():
                poll_task.cancel()
                await asyncio.gather(poll_task, return_exceptions=True)

        assert len(created_conns) == (0 if phase == "tls_handshake" else 1)
        assert all(conn.sock is None for conn in created_conns)
        assert not vault_called.is_set()
        assert events() == []
        assert _inbox_entries() == []

    asyncio.run(within(check()))


def test_cancellation_during_cdn_redirect_hop_and_non_document_open(
    tmp_path, monkeypatch, loopback_tls_contexts
):
    """Cancel on redirect hop 2 and on non-document header wait closes and leaks nothing."""
    server_ctx, client_ctx = loopback_tls_contexts
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]

    hop2_entered = threading.Event()
    hop2_disconnected = threading.Event()
    csv_entered = threading.Event()
    csv_disconnected = threading.Event()
    release_server = threading.Event()
    seen_paths: list[str] = []

    def serve_loop():
        srv.settimeout(5.0)
        while not release_server.is_set():
            try:
                raw_peer, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                tls_peer = server_ctx.wrap_socket(raw_peer, server_side=True)
            except OSError:
                raw_peer.close()
                continue
            try:
                req = _read_http_request_head(tls_peer).decode(
                    "latin-1", errors="replace"
                )
                first_line = req.splitlines()[0] if req else ""
                req_path = first_line.split(" ")[1] if " " in first_line else ""
                seen_paths.append(req_path)
                if req_path.startswith("/attachments/p1/a1/hop1.pdf"):
                    tls_peer.sendall(
                        b"HTTP/1.1 302 Found\r\n"
                        b"Location: /attachments/p1/a1/hop2.pdf\r\n"
                        b"Connection: close\r\n"
                        b"Content-Length: 0\r\n\r\n"
                    )
                elif req_path.startswith("/attachments/p1/a1/hop2.pdf"):
                    hop2_entered.set()
                    _wait_peer_disconnect(tls_peer, release_server, hop2_disconnected)
                elif req_path.startswith("/attachments/p1/a1/slow.csv"):
                    csv_entered.set()
                    _wait_peer_disconnect(tls_peer, release_server, csv_disconnected)
            except OSError:
                pass
            finally:
                tls_peer.close()
                raw_peer.close()

    server_thread = threading.Thread(target=serve_loop, daemon=True)
    server_thread.start()
    _loopback_cdn(monkeypatch, port, client_ctx)

    try:
        # 1. Document redirect hop 2 blocked in header wait.
        cancel_doc = Cancel()
        doc_errors: list[BaseException] = []

        def run_doc():
            try:
                inbox.save(
                    [inbox.media(doc_part(url=doc_url("hop1.pdf"), size=100))],
                    "a" * 32,
                    inbox=tmp_path / "inbox-doc",
                    documents=DocumentsClient(port=1),
                    cancel=cancel_doc,
                )
            except BaseException as exc:  # noqa: BLE001
                doc_errors.append(exc)

        t_doc = threading.Thread(target=run_doc)
        t_doc.start()
        assert hop2_entered.wait(5.0)
        cancel_doc.set()
        t_doc.join(timeout=2.0)
        assert not t_doc.is_alive()
        assert hop2_disconnected.wait(2.0)
        assert len(doc_errors) == 1 and isinstance(doc_errors[0], Canceled)
        assert cancel_doc._closers == []
        assert not (tmp_path / "inbox-doc").exists()

        # 2. Non-document (CSV) blocked in header wait.
        cancel_csv = Cancel()
        csv_errors: list[BaseException] = []

        def run_csv():
            try:
                inbox.save(
                    [inbox.media(part(doc_url("slow.csv"), mime="text/csv", size=100))],
                    "b" * 32,
                    inbox=tmp_path / "inbox-csv",
                    cancel=cancel_csv,
                )
            except BaseException as exc:  # noqa: BLE001
                csv_errors.append(exc)

        t_csv = threading.Thread(target=run_csv)
        t_csv.start()
        assert csv_entered.wait(5.0)
        cancel_csv.set()
        t_csv.join(timeout=2.0)
        assert not t_csv.is_alive()
        assert csv_disconnected.wait(2.0)
        assert len(csv_errors) == 1 and isinstance(csv_errors[0], Canceled)
        assert cancel_csv._closers == []
        csv_dir = tmp_path / "inbox-csv" / ("b" * 32)
        assert not csv_dir.exists() or list(csv_dir.iterdir()) == []
    finally:
        release_server.set()
        srv.close()
        server_thread.join(timeout=5.0)

    assert any(p.startswith("/attachments/p1/a1/hop1.pdf") for p in seen_paths)
    assert "/attachments/p1/a1/hop2.pdf" in seen_paths
    assert any(p.startswith("/attachments/p1/a1/slow.csv") for p in seen_paths)


def test_real_cdn_response_preserves_redirect_allowlist_deadline_deregistration_and_no_leaks(
    tmp_path, monkeypatch, loopback_tls_contexts, caplog
):
    """Real CDN transport preserves redirects, allowlist, deadlines, privacy, and no leaks."""
    caplog.set_level(logging.DEBUG)
    server_ctx, client_ctx = loopback_tls_contexts
    pdf = _minimal_pdf(b"REAL-TLS-PDF")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    port = srv.getsockname()[1]

    stop_server = threading.Event()
    race_entered = threading.Event()

    def serve_loop():
        srv.settimeout(0.2)
        while not stop_server.is_set():
            try:
                raw_peer, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                tls_peer = server_ctx.wrap_socket(raw_peer, server_side=True)
            except OSError:
                raw_peer.close()
                continue
            try:
                req = _read_http_request_head(tls_peer).decode(
                    "latin-1", errors="replace"
                )
                first_line = req.splitlines()[0] if req else ""
                req_path = first_line.split(" ")[1] if " " in first_line else ""
                if req_path.startswith("/attachments/p1/a1/redir.pdf"):
                    tls_peer.sendall(
                        b"HTTP/1.1 302 Found\r\n"
                        b"Location: /attachments/p1/a1/final.pdf\r\n"
                        b"Connection: close\r\n"
                        b"Content-Length: 0\r\n\r\n"
                    )
                elif req_path == "/attachments/p1/a1/final.pdf":
                    tls_peer.sendall(
                        f"HTTP/1.1 200 OK\r\n"
                        f"Connection: close\r\n"
                        f"Content-Length: {len(pdf)}\r\n\r\n".encode("ascii")
                        + pdf
                    )
                elif req_path.startswith("/attachments/p1/a1/offhost.pdf"):
                    tls_peer.sendall(
                        f"HTTP/1.1 302 Found\r\n"
                        f"Location: https://evil.example/{REDIRECT_CANARY}?{TOKEN_CANARY}\r\n"
                        f"Connection: close\r\n"
                        f"Content-Length: 0\r\n\r\n".encode("ascii")
                    )
                elif req_path.startswith("/attachments/p1/a1/race.pdf"):
                    race_entered.set()
                    time.sleep(0.05)
                    tls_peer.sendall(
                        f"HTTP/1.1 200 OK\r\n"
                        f"Connection: close\r\n"
                        f"Content-Length: {len(pdf)}\r\n\r\n".encode("ascii")
                        + pdf
                    )
            except OSError:
                pass
            finally:
                tls_peer.close()
                raw_peer.close()

    server_thread = threading.Thread(target=serve_loop, daemon=True)
    server_thread.start()

    seen_targets: list[tuple[str, int]] = []
    created_conns: list[Any] = []
    _loopback_cdn(
        monkeypatch, port, client_ctx, seen_targets=seen_targets, created=created_conns
    )

    try:
        with ScratchVault(tmp_path) as vault:
            # 1. Pre-canceled handle opens zero connections and leaks zero closers.
            pre_cancel = Cancel()
            pre_cancel.set()
            with pytest.raises(Canceled):
                inbox.save(
                    [inbox.media(doc_part(url=doc_url("redir.pdf"), size=len(pdf)))],
                    "a" * 32,
                    inbox=tmp_path / "inbox",
                    documents=vault.client,
                    cancel=pre_cancel,
                )
            assert created_conns == []
            assert pre_cancel._closers == []

            # 2. Same-host redirect + Connection: close vaults encrypted bytes & deregisters.
            ok_cancel = Cancel()
            lines = inbox.save(
                [inbox.media(doc_part(url=doc_url("redir.pdf"), size=len(pdf)))],
                "b" * 32,
                inbox=tmp_path / "inbox",
                documents=vault.client,
                cancel=ok_cancel,
            )
            doc_id = DOC_LINE_RE.fullmatch(lines[0]).group(1)
            assert vault.app.state.store.open_original(doc_id) == pdf
            assert ok_cancel._closers == []
            assert len(created_conns) == 2
            assert all(c.sock is None for c in created_conns)
            assert seen_targets == [
                (cdn_transport.CDN_HOST, 443),
                (cdn_transport.CDN_HOST, 443),
            ]
            assert not (tmp_path / "inbox").exists()

            # 3. Off-host redirect fails closed after hop 1 and deregisters cleanly.
            off_cancel = Cancel()
            before_count = len(created_conns)
            lines = inbox.save(
                [inbox.media(doc_part(url=doc_url("offhost.pdf"), size=len(pdf)))],
                "c" * 32,
                inbox=tmp_path / "inbox",
                documents=vault.client,
                cancel=off_cancel,
            )
            assert lines == [
                "[document 1: could not download from iMessage, not saved; please resend]"
            ]
            assert len(created_conns) == before_count + 1
            assert off_cancel._closers == []

            # 4. Expired deadline before open fails closed and deregisters cleanly.
            dl_cancel = Cancel()
            ticks = iter([0.0, 0.0, 500.0, 500.0])
            lines = inbox.save(
                [inbox.media(doc_part(url=doc_url("redir.pdf"), size=len(pdf)))],
                "d" * 32,
                inbox=tmp_path / "inbox",
                clock=lambda: next(ticks, 500.0),
                documents=vault.client,
                cancel=dl_cancel,
            )
            assert lines == [
                "[document 1: could not download from iMessage, not saved; please resend]"
            ]
            assert dl_cancel._closers == []

            # 5. Concurrent cancel-vs-open race leaves zero leaks and no unexpected errors.
            for idx in range(5):
                race_entered.clear()
                race_cancel = Cancel()
                outcome: list[object] = []

                def run_race(n=idx, c=race_cancel, out=outcome):
                    try:
                        out.append(
                            inbox.save(
                                [
                                    inbox.media(
                                        doc_part(
                                            url=doc_url("race.pdf"),
                                            size=len(pdf),
                                            part_id=f"race-{n}",
                                        )
                                    )
                                ],
                                f"{n + 10:032x}",
                                inbox=tmp_path / "inbox",
                                documents=vault.client,
                                cancel=c,
                            )
                        )
                    except BaseException as exc:  # noqa: BLE001
                        out.append(exc)

                t = threading.Thread(target=run_race)
                t.start()
                if idx % 2 == 0:
                    race_entered.wait(2.0)
                race_cancel.set()
                t.join(timeout=3.0)
                assert not t.is_alive()
                assert race_cancel._closers == []
                assert len(outcome) == 1
                assert isinstance(outcome[0], (Canceled, list))
            assert not (tmp_path / "inbox").exists()

            # 6. Privacy: logs never leak the URL or redirect target.
            log_blob = "\n".join(
                record.getMessage()
                for record in caplog.records
                if not record.name.startswith(("uvicorn", "httpx2", "httpcore"))
            )
            for secret in (
                TOKEN_CANARY,
                PATH_CANARY,
                REDIRECT_CANARY,
                "linqapp",
                "evil.example",
            ):
                assert secret not in log_blob
    finally:
        stop_server.set()
        srv.close()
        server_thread.join(timeout=5.0)


def test_cancellation_during_loopback_response_body_read_with_connection_close():
    """Cancel while DocumentsClient reads a stalled response body under Connection: close."""
    pdf = _minimal_pdf()
    body_stalled = threading.Event()
    saw_disconnect = threading.Event()
    release_server = threading.Event()

    class StalledBodyVault(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.send_header("Content-Length", "128")
            self.end_headers()
            self.wfile.write(b'{"id":"doc_')
            self.wfile.flush()
            body_stalled.set()
            _wait_peer_disconnect(self.connection, release_server, saw_disconnect)

        def log_message(self, *_args):
            pass

    with raw_loopback_server(StalledBodyVault) as (port, _):
        cancel = Cancel()
        client = DocumentsClient(port=port)
        errors: list[BaseException] = []

        def run_ingest():
            try:
                client.ingest(
                    pdf,
                    mime="application/pdf",
                    external_id="imsg_" + "b" * 64,
                    cancel=cancel,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=run_ingest)
        thread.start()
        try:
            assert body_stalled.wait(5.0)
            time.sleep(0.05)
            cancel.set()
            thread.join(timeout=2.0)
            assert not thread.is_alive()
            assert saw_disconnect.wait(2.0)
        finally:
            release_server.set()
            thread.join(timeout=5.0)
        assert len(errors) == 1 and isinstance(errors[0], Canceled)
        assert cancel._closers == []


_INTAKE_PHASES = (
    "dns",
    "connect",
    "tls_wrap",
    "tls",
    "send",
    "headers",
    "redirect",
    "body",
    "vault_connect",
    "vault_send",
    "vault_headers",
    "vault_body",
    "enqueue",
)


@pytest.mark.parametrize(
    "action,phase",
    [
        ("success", ""),
        ("restart_duplicate", ""),
        ("duplicate_input", ""),
        ("timeout", "dns"),
        *((action, phase) for action in ("cancel", "fail") for phase in _INTAKE_PHASES),
    ],
    ids=lambda value: value or None,
)
def test_public_intake_lifecycle_table(
    action,
    phase,
    tmp_path,
    monkeypatch,
    loopback_tls_contexts,
    caplog,
):
    """Poll with real HTTPS, real vault and real admissions; fault one step at a time."""
    server_ctx, client_ctx = loopback_tls_contexts
    pdf = _minimal_pdf()
    entered, worker_done = threading.Event(), threading.Event()
    children, tls_sockets, raw_sockets = [], [], []
    cancel = None
    marker = tmp_path / "dns-entered"

    class CdnTestServer(ThreadingHTTPServer):
        def handle_error(self, request, address):
            # Injected client-side aborts can cut short the peer handshake/write.
            if not isinstance(sys.exception(), OSError):
                super().handle_error(request, address)

    class CdnPeer(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(2)
            self.request = server_ctx.wrap_socket(self.request, server_side=True)
            self.request.settimeout(2)
            super().setup()

        def do_GET(self):
            redirect = self.path.startswith("/attachments/p1/a1/start.pdf")
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header("Location", "/final.pdf")
            self.send_header("Content-Length", str(0 if redirect else len(pdf)))
            self.end_headers()
            if not redirect:
                self.wfile.write(pdf)

        def log_message(self, *_args):
            pass

    def checkpoint(name):
        if name != phase:
            return
        entered.set()
        if action == "cancel":
            assert cancel.event.wait(2), "intake did not propagate cancellation"
            documents_client.check_cancel(cancel)
        if action == "fail":
            raise OSError(ERROR_DETAIL_CANARY)

    def instrument(owner, method, name, *, when=lambda *_: True):
        original = getattr(owner, method)

        def operation(*args, **kwargs):
            if when(*args):
                checkpoint(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, method, operation)

    save = inbox.save

    def observe_save(*args, **kwargs):
        nonlocal cancel
        cancel = kwargs["cancel"]
        try:
            return save(*args, **kwargs)
        finally:
            worker_done.set()

    popen = cdn_transport.subprocess.Popen

    def observe_child(args, **kwargs):
        assert args[-1] == cdn_transport.CDN_HOST and kwargs["env"] == {}
        for canary in (
            TOKEN_CANARY,
            PATH_CANARY,
            FILENAME_CANARY,
            BODY_CANARY.decode(),
        ):
            assert all(canary not in arg for arg in args)
        child = popen(args, **kwargs)
        children.append(child)
        return child

    def wrap_socket(ctx, raw, *args, **kwargs):
        if ctx is client_ctx:
            checkpoint("tls_wrap")
            assert kwargs["server_hostname"] == cdn_transport.CDN_HOST
        wrapped = real_wrap(ctx, raw, *args, **kwargs)
        if ctx is client_ctx:
            tls_sockets.append(wrapped)
        return wrapped

    real_wrap = ssl.SSLContext.wrap_socket
    with (
        raw_loopback_server(CdnPeer, server_cls=CdnTestServer) as (port, _),
        ScratchVault(tmp_path) as vault,
    ):
        _loopback_cdn(monkeypatch, port, client_ctx)
        monkeypatch.setattr(inbox, "save", observe_save)
        monkeypatch.setattr(cdn_transport.subprocess, "Popen", observe_child)
        monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
        # Use an actual indefinitely blocked child for DNS, not a resolver stub
        # that returns once cancellation is signaled. The marker proves it ran.
        if phase == "dns":
            if action in ("cancel", "timeout"):
                monkeypatch.setattr(
                    cdn_transport,
                    "_RESOLVE",
                    f"from pathlib import Path\nimport time\n"
                    f"Path({str(marker)!r}).touch()\ntime.sleep(30)",
                )
            elif action == "fail":
                monkeypatch.setattr(cdn_transport, "_RESOLVE", "raise SystemExit(1)")
            if action == "timeout":
                monkeypatch.setattr(inbox, "TIMEOUT_SECONDS", 0.35)
        else:
            connect_ex = socket.socket.connect_ex

            def observe_connect(sock, address):
                if address[1] == port:
                    raw_sockets.append(sock)
                    checkpoint("connect")
                return connect_ex(sock, address)

            monkeypatch.setattr(socket.socket, "connect_ex", observe_connect)
            instrument(
                ssl.SSLSocket,
                "do_handshake",
                "tls",
                when=lambda sock: sock in tls_sockets,
            )
            instrument(cdn_transport._Wire, "sendall", "send")
            instrument(
                cdn_transport.HTTPResponse,
                "begin",
                "headers",
                when=lambda response: (
                    response.fp is not None
                    and isinstance(response.fp.raw, cdn_transport._Reader)
                ),
            )
            instrument(
                cdn_transport.HTTPResponse,
                "getheader",
                "redirect",
                when=lambda _, name, *rest: name == "location",
            )
            instrument(
                cdn_transport.HTTPResponse,
                "read1",
                "body",
                when=lambda response, *_: (
                    response.fp is not None
                    and isinstance(response.fp.raw, cdn_transport._Reader)
                ),
            )
            on_vault = lambda conn, *_: conn.port == vault.port
            instrument(RealHTTPConnection, "connect", "vault_connect", when=on_vault)
            instrument(RealHTTPConnection, "send", "vault_send", when=on_vault)
            instrument(
                RealHTTPConnection, "getresponse", "vault_headers", when=on_vault
            )
            instrument(documents_client, "_read_response_bytes", "vault_body")

        async def check():
            main, service, adapter, linq, clock = await setup_with_docs(
                None, vault.client
            )
            media_only(
                linq,
                clock,
                1,
                doc_part(url=doc_url(f"start.pdf/{PATH_CANARY}"), size=len(pdf)),
            )
            if action == "duplicate_input":
                linq.messages[CHAT].append(linq.messages[CHAT][0])
            if phase == "enqueue" or action == "restart_duplicate":

                async def interrupt_enqueue(_event):
                    if action == "cancel":
                        entered.set()
                        await asyncio.wait_for(asyncio.Future(), 2)
                    raise OSError(ERROR_DETAIL_CANARY)

                service.runner.enqueue = interrupt_enqueue
            started = time.monotonic()
            if action == "cancel":
                task = asyncio.create_task(adapter.poll())
                try:
                    if phase == "dns":
                        async with asyncio.timeout(3):
                            while not marker.exists():
                                await asyncio.sleep(0.005)
                        assert children[0].poll() is None  # running, not completed
                    else:
                        assert await asyncio.to_thread(entered.wait, 3)
                    assert not task.done()
                    started = time.monotonic()
                    task.cancel()
                    # A second shutdown/cancel request must not detach the join.
                    await asyncio.sleep(0)
                    task.cancel()
                    done, _ = await asyncio.wait({task}, timeout=0.5)
                    assert task in done, f"intake worker still blocked in {phase}"
                    with pytest.raises(asyncio.CancelledError):
                        task.result()
                    assert worker_done.is_set(), (
                        "poll ended before the intake worker joined"
                    )
                    assert events() == []
                    if phase == "dns":
                        print(
                            f"held DNS: cancel-to-join={time.monotonic() - started:.3f}s"
                        )
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.wait({task}, timeout=3)
            elif phase == "enqueue" or action == "restart_duplicate":
                with pytest.raises(OSError, match=ERROR_DETAIL_CANARY):
                    await adapter.poll()
                assert events() == []
                if action == "restart_duplicate":
                    assert vault.row_counts() == (1, 1)
                    [doc_id] = rows_from_vault(vault)
                    vault.complete_document(doc_id)
                    linq.messages[CHAT][0]["parts"][0]["url"] = doc_url(
                        "start.pdf", token="ROTATED"
                    )
                    service.runner.enqueue = main.enqueue
                    restarted = IMessageAdapter(
                        service,
                        environ=ENV,
                        transport=linq,
                        sleep=lambda _: None,
                        now=clock,
                        documents_client=vault.client,
                    )
                    await restarted.poll()
                    assert rows_from_vault(vault) == [doc_id]
            else:
                await adapter.poll()
                if action == "duplicate_input":
                    connections = len(children)
                    await adapter.poll()
                    assert len(children) == connections
                if action == "timeout":
                    assert marker.exists() and time.monotonic() - started < 1.5
            successful = action in ("success", "restart_duplicate", "duplicate_input")
            counts = vault.row_counts()
            if successful or phase == "enqueue":
                assert counts == (1, 1)
            elif phase in ("vault_headers", "vault_body"):
                # Once the POST is sent, the vault can commit before reply loss.
                assert counts in ((0, 0), (1, 1))
            else:
                assert counts == (0, 0)
            if successful:
                [event] = events()
                [doc_id] = rows_from_vault(vault)
                assert event["text"].endswith(
                    f"[document received: {doc_id}, processing locally]"
                )
                assert vault.app.state.store.open_original(doc_id) == pdf
            elif action != "cancel" and phase != "enqueue":
                [event] = events()
                assert (
                    "not saved" in event["text"]
                    and "document received" not in event["text"]
                )
            assert not _inbox_entries()
            for secret in (
                TOKEN_CANARY,
                PATH_CANARY,
                FILENAME_CANARY,
                BODY_CANARY.decode(),
                ERROR_DETAIL_CANARY,
            ):
                assert secret not in repr(events()) and secret not in caplog.text
            assert all(sock.fileno() == -1 for sock in raw_sockets + tls_sockets)
            assert children and all(
                child.returncode is not None and child.stdout.closed
                for child in children
            )
            if phase == "dns" and action in ("cancel", "timeout"):
                assert [child.returncode for child in children] == [-signal.SIGKILL]
            # Popen status plus waitpid prove reaping, not just signaling.
            for child in children:
                with pytest.raises(ChildProcessError):
                    os.waitpid(child.pid, os.WNOHANG)  # noqa: ASYNC222 - nonblocking

        asyncio.run(within(check()))


def rows_from_vault(vault):
    with closing(sqlite3.connect(vault.db_path)) as db:
        return [doc_id for (doc_id,) in db.execute("SELECT id FROM documents")]
