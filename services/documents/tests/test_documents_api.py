"""R2 HTTP contract against an isolated vault and an in-memory test key."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core.config import log_dir
from nm_svc_documents.app import create_app
from nm_svc_documents.keys import InMemoryKeyAdapter
from starlette.datastructures import Headers

DOCS = "/documents/api/documents"
TRASH = "/documents/api/trash"
TAX = "/documents/api/tax"
MISSING = "doc_" + "0" * 32
KEY = b"synthetic-r2-key-canary-12345678"
FILENAME = "SYNTHETIC-FILENAME-CANARY.pdf"
TITLE = "Synthetic Title Canary"
OCR = "Résumé qu\u200bartz. Synthetic OCR Canary."
ORIGINAL = b"%PDF-1.7\nSYNTHETIC-ORIGINAL-CANARY\n" + b"a" * (128 * 1024)
INVALID = "SYNTHETIC-REJECT-CANARY"


@pytest.fixture
def vault(tmp_path):
    app = create_app(
        key_adapter=InMemoryKeyAdapter.from_key(KEY), db_path=tmp_path / "docs.db"
    )
    with TestClient(app) as client:
        # Acknowledge only after startup so the worker does not race fixture jobs.
        app.state.store.acknowledge_recovery()
        yield app, client


def _seed(app, text=OCR, title=TITLE):
    store = app.state.store
    metadata = {
        "display_name": title,
        "original_filename": FILENAME,
        "tags": ["test-tag"],
    }
    result = store.ingest(
        ORIGINAL, mime="application/pdf", source_kind="web", metadata=metadata
    )
    claim = store.claim_next_job()
    assert claim.document_id == result.id
    store.complete_job(
        result.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        state="ready",
        review_state="none",
        metadata=metadata,
        text=text,
    )
    return result.id


def _error(response, status, code):
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"code", "detail"}
    assert response.json()["code"] == code
    assert INVALID not in response.text


def _version(response, status=200):
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    version = response.json()["version"]
    assert response.headers["etag"] == f'"v{version}"'
    return version


def test_route_inventory_and_reads_do_not_mutate(vault):
    app, client = vault
    path = f"{DOCS}/{{id}}"
    trash = f"{TRASH}/{{id}}"
    tax = f"{TAX}/{{year}}"
    assert {
        (method, route.path) for route in app.routes for method in route.methods
    } == {
        ("GET", "/documents/healthz"),
        ("POST", DOCS),
        ("GET", DOCS),
        ("GET", path),
        ("GET", path + "/raw"),
        ("GET", path + "/text"),
        ("PATCH", path),
        ("POST", path + "/reprocess"),
        ("DELETE", path),
        ("POST", trash + "/restore"),
        ("DELETE", trash),
        ("GET", tax),
        ("GET", tax + "/export"),
    }
    for suffix in ("", "/raw", "/text"):
        _error(client.get(f"{DOCS}/{MISSING}{suffix}"), 404, "document_not_found")
    doc_id = _seed(app)
    path = f"{DOCS}/{doc_id}"
    detail = client.get(path)
    version = _version(detail)
    assert detail.json()["metadata"]["display_name"] == TITLE
    assert OCR not in detail.text and FILENAME not in detail.text
    text = client.get(path + "/text?page=1&offset=1&limit=6")
    assert _version(text) == version
    assert text.json()["text"] == OCR[1:7] and text.json()["next_offset"] == 7
    assert client.get(path + "/text").json()["text"] == OCR
    for url in (f"{path}/reprocess", f"{TRASH}/{doc_id}/restore", f"{TRASH}/{doc_id}"):
        _error(client.get(url), 405, "method_not_allowed")
    assert _version(client.get(path)) == version


def test_list_search_pagination_and_filters(vault):
    app, client = vault
    first = _seed(app)
    second = _seed(app, text="Quartz only", title="Second synthetic record")
    page = client.get(DOCS, params={"limit": 1, "tag": "test-tag"})
    assert page.headers["cache-control"] == "no-store"
    payload = page.json()
    assert payload["has_more"] and payload["items"][0]["id"] == second
    assert payload["items"][0]["snippet"] is None
    next_page = client.get(
        DOCS, params={"limit": 1, "tag": "test-tag", "cursor": payload["next_cursor"]}
    )
    assert [row["id"] for row in next_page.json()["items"]] == [first]
    matches = client.get(DOCS, params={"q": "quartz resume"})
    assert matches.headers["cache-control"] == "no-store"
    (hit,) = matches.json()["items"]
    assert hit["id"] == first and hit["snippet"] is not None
    assert FILENAME not in matches.text
    assert client.get(DOCS, params={"q": "quart"}).json()["items"] == []


@pytest.mark.parametrize(
    ("suffix", "query", "code"),
    [
        ("", "q=%FF", "invalid_search_query"),
        ("", "q=%GG", "invalid_search_query"),
        ("", "q=a&q=b", "invalid_query"),
        ("", "unknown=" + INVALID, "invalid_query"),
        ("", "q=" + "x" * 2048, "invalid_query"),
        ("", "limit=101", "invalid_pagination"),
        ("", "cursor=" + "a" * 257, "invalid_pagination"),
        ("", "trash=1", "invalid_filter"),
        ("/detail", "trash=true", "invalid_query"),
        ("/raw", "download=1", "invalid_query"),
        ("/text", "page=101", "invalid_text_range"),
        ("/text", "offset=2000001", "invalid_text_range"),
        ("/text", "limit=200001", "invalid_text_range"),
    ],
)
def test_strict_query(vault, suffix, query, code):
    _, client = vault
    path = (
        DOCS
        if not suffix
        else f"{DOCS}/{MISSING}" + ("" if suffix == "/detail" else suffix)
    )
    _error(client.get(f"{path}?{query}"), 422, code)


def test_patch_cas_and_request_guard(vault):
    app, client = vault
    path = f"{DOCS}/{_seed(app)}"
    before = client.get(path)
    version = _version(before)
    payload = {
        "expected_version": version,
        "display_name": "Edited sample",
        "category": "other",
        "confirmations": {"category": True},
    }
    blocked = client.patch(
        path, json=payload, headers={"Origin": "https://invalid.example"}
    )
    assert blocked.status_code == 403 and blocked.headers["cache-control"] == "no-store"
    _error(
        client.patch(path, json=payload, headers={"If-Match": f'"v{version + 1}"'}),
        422,
        "invalid_version",
    )
    _error(
        client.patch(path, json={**payload, "original_filename": INVALID}),
        422,
        "unknown_field",
    )
    _error(
        client.patch(path, json={**payload, "expected_version": True}),
        422,
        "invalid_version",
    )
    assert _version(client.get(path)) == version
    changed = client.patch(
        path,
        json={k: v for k, v in payload.items() if k != "expected_version"},
        headers={"If-Match": before.headers["etag"]},
    )
    assert _version(changed) == version + 1
    assert changed.json()["metadata"]["display_name"] == "Edited sample"
    assert changed.json()["metadata"]["confirmations"]["category"] is True
    _error(client.patch(path, json=payload), 409, "version_conflict")


@pytest.mark.parametrize(
    ("body", "headers", "status", "code"),
    [
        (b'{"expected_version":2,"expected_version":3}', {}, 422, "invalid_json"),
        (
            b'{"confirmations":{"display_name":true,"display_name":false}}',
            {},
            422,
            "invalid_json",
        ),
        (b'{"display_name":NaN}', {}, 422, "invalid_json"),
        (b'["not an object"]', {}, 422, "invalid_json"),
        (b'{"a":"\xff"}', {}, 422, "invalid_json"),
        (b"{}", {"Content-Type": "text/plain"}, 415, "unsupported_media_type"),
        (b"{}", {"Content-Encoding": "gzip"}, 415, "unsupported_content_encoding"),
        (b"{}", {"Content-Length": "3"}, 400, "incomplete_body"),
        (b"{}", {"Content-Length": "1"}, 400, "invalid_content_length"),
        (b" " * 65537, {}, 413, "request_too_large"),
    ],
)
def test_json_validation(vault, body, headers, status, code):
    _, client = vault
    _error(
        client.patch(
            f"{DOCS}/{MISSING}",
            content=body,
            headers={"Content-Type": "application/json", **headers},
        ),
        status,
        code,
    )


def test_streamed_json_limit(vault):
    app, _ = vault
    chunks = iter([b" " * 65536, b" "])
    sent = []

    async def receive():
        chunk = next(chunks, None)
        assert chunk is not None, "oversize reader consumed a third chunk"
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message):
        sent.append(message)

    path = f"{DOCS}/{MISSING}"
    scope = {
        "type": "http",
        "method": "PATCH",
        "path": path,
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"transfer-encoding", b"chunked"),
        ],
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=5))
    assert sent[0]["status"] == 413
    assert b'"code":"request_too_large"' in sent[1]["body"]


def test_reprocess_wakes_only_after_commit(vault, monkeypatch):
    app, client = vault
    doc_id = _seed(app)
    path = f"{DOCS}/{doc_id}"
    version = client.get(path).json()["version"]
    seen = []

    def wake():
        # Read via a different DB connection and check we are off the event loop.
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        seen.append(app.state.store.get_document(doc_id).state)

    monkeypatch.setattr(app.state.runner, "wake", wake)
    _error(
        client.post(path + "/reprocess", json={"expected_version": version - 1}),
        409,
        "version_conflict",
    )
    assert seen == []
    queued = client.post(path + "/reprocess", json={"expected_version": version})
    assert _version(queued, 202) == version + 1
    assert queued.json()["job_state"] == "pending"
    _error(
        client.post(path + "/reprocess", headers={"If-Match": queued.headers["etag"]}),
        409,
        "document_processing",
    )
    assert seen == ["processing"]


def test_trash_restore_purge_require_cas_and_exact_token(vault):
    app, client = vault
    doc_id = _seed(app)
    path, trash = f"{DOCS}/{doc_id}", f"{TRASH}/{doc_id}"
    version = client.get(path).json()["version"]
    token = f"purge:{doc_id}"
    _error(client.delete(path), 422, "invalid_version")
    _error(
        client.request(
            "DELETE", trash, json={"expected_version": version, "confirmation": token}
        ),
        409,
        "document_not_trashed",
    )
    deleted = client.delete(path, params={"expected_version": version})
    assert _version(deleted) == version + 1
    assert deleted.json()["deleted_at"] is not None
    assert client.get(DOCS).json()["items"] == []
    assert [
        item["id"] for item in client.get(DOCS + "?trash=true").json()["items"]
    ] == [doc_id]
    _error(
        client.post(trash + "/restore", json={"expected_version": version}),
        409,
        "version_conflict",
    )
    restored = client.post(
        trash + "/restore", headers={"If-Match": deleted.headers["etag"]}
    )
    assert _version(restored) == version + 2 and restored.json()["deleted_at"] is None
    redel = client.delete(path, headers={"If-Match": restored.headers["etag"]})
    current = _version(redel)
    for invalid in (INVALID, token.upper(), "é"):
        _error(
            client.request(
                "DELETE",
                trash,
                json={"expected_version": current, "confirmation": invalid},
            ),
            422,
            "invalid_purge_confirmation",
        )
    _error(
        client.request(
            "DELETE",
            trash,
            json={"expected_version": current - 1, "confirmation": token},
        ),
        409,
        "version_conflict",
    )
    receipt = client.request(
        "DELETE",
        trash,
        headers={"If-Match": redel.headers["etag"]},
        json={"confirmation": token},
    )
    assert receipt.status_code == 200
    assert receipt.headers["cache-control"] == "no-store"
    assert (
        receipt.json()["purged_version"] == current
        and "age out" in receipt.json()["backup_notice"]
    )
    _error(client.get(f"{path}/raw"), 404, "document_not_found")


def test_raw_full_ranges_and_if_range(vault):
    app, client = vault
    doc_id = _seed(app)
    path = f"{DOCS}/{doc_id}/raw"
    full = client.get(path)
    assert full.status_code == 200 and full.content == ORIGINAL
    for header, start, end in [
        ("bytes=1-65538", 1, 65539),
        ("bytes=-10", len(ORIGINAL) - 10, len(ORIGINAL)),
        ("bytes=9-", 9, len(ORIGINAL)),
        ("bytes=1-999999", 1, len(ORIGINAL)),
    ]:
        part = client.get(
            path, headers={"Range": header, "If-Range": full.headers["etag"]}
        )
        assert part.status_code == 206 and part.content == ORIGINAL[start:end]
        assert (
            part.headers["Content-Range"] == f"bytes {start}-{end - 1}/{len(ORIGINAL)}"
        )
        assert part.headers["Content-Length"] == str(end - start)
        assert (
            part.headers["Content-Disposition"] == full.headers["Content-Disposition"]
        )
        assert part.headers["Cache-Control"] == "no-store"
    assert full.headers["Cache-Control"] == "no-store"
    assert full.headers["Content-Length"] == str(len(ORIGINAL))
    assert full.headers["Accept-Ranges"] == "bytes"
    assert full.headers["Content-Type"] == "application/pdf"
    assert (
        full.headers["Content-Disposition"]
        == f'attachment; filename="document-{doc_id}.pdf"'
    )
    ignored = client.get(path, headers={"Range": "bytes=0-0", "If-Range": '"stale"'})
    assert ignored.status_code == 200 and ignored.content == ORIGINAL
    for value in (
        "bytes=0-0,2-4",
        "bytes=-0",
        "bytes=2-1",
        "bytes=-",
        INVALID,
        "bytes=" + "9" * 100,
        f"bytes={len(ORIGINAL)}-",
    ):
        rejected = client.get(path, headers={"Range": value})
        _error(rejected, 416, "invalid_range")
        assert rejected.headers["Content-Range"] == f"bytes */{len(ORIGINAL)}"
        assert "content-disposition" not in rejected.headers


@pytest.mark.parametrize("mode", ["disabled", "setup", "key_unavailable"])
def test_not_ready_gates_all_routes(tmp_path, mode):
    db = tmp_path / "vault.db"
    adapter = InMemoryKeyAdapter.from_key(KEY)
    if mode != "setup":
        adapter = InMemoryKeyAdapter.unavailable(
            "key_missing" if mode == "disabled" else "key_unavailable"
        )
    app = create_app(key_adapter=adapter, db_path=db)
    code = "key_unavailable" if mode == "key_unavailable" else "setup_required"
    with TestClient(app) as client:
        assert client.get("/documents/healthz").json() == {
            "status": "ok",
            "readiness": code,
        }
        path, trash = f"{DOCS}/{MISSING}", f"{TRASH}/{MISSING}"
        for method, url in (
            ("GET", DOCS),
            ("POST", DOCS),
            ("GET", path),
            ("GET", path + "/text"),
            ("GET", path + "/raw"),
            ("PATCH", path),
            ("POST", path + "/reprocess"),
            ("DELETE", path),
            ("POST", trash + "/restore"),
            ("DELETE", trash),
            ("GET", f"{TAX}/2025"),
            ("GET", f"{TAX}/2025/export"),
        ):
            _error(client.request(method, url), 503, code)


def test_corrupted_original_never_starts_binary_response(vault, tmp_path):
    app, client = vault
    doc_id = _seed(app)
    with closing(sqlite3.connect(tmp_path / "docs.db")) as db, db:
        db.execute(
            "UPDATE documents SET original_ciphertext=zeroblob(ciphertext_size) WHERE id=?",
            (doc_id,),
        )
    for headers in ({}, {"Range": "bytes=0-9"}, {"Range": "bytes=999999-"}):
        response = client.get(f"{DOCS}/{doc_id}/raw", headers=headers)
        _error(response, 503, "vault_corrupted")
        assert (
            "content-disposition" not in response.headers
            and "content-range" not in response.headers
        )


def test_plaintext_never_reaches_logs_errors_or_files(
    vault, tmp_path, caplog, monkeypatch
):
    app, client = vault
    caplog.set_level(logging.INFO, logger="nm_core")
    doc_id = _seed(app)
    path = f"{DOCS}/{doc_id}"
    assert client.get(DOCS, params={"q": "Synthetic OCR Canary"}).status_code == 200
    assert client.get(path + "/text").status_code == 200
    assert client.get(path + "/raw", headers={"Range": "bytes=1-50"}).status_code == 206
    _error(
        client.patch(path, json={"expected_version": 2, INVALID: INVALID}),
        422,
        "unknown_field",
    )

    def fail(*_args, **_kwargs):
        # TestClient defaults to re-raising exceptions; this must not escape to uvicorn.
        raise RuntimeError(INVALID)

    monkeypatch.setattr(app.state.store, "list_documents", fail)
    _error(client.get(DOCS, params={"q": INVALID}), 500, "internal_error")
    output = b"\n".join(
        p.read_bytes()
        for p in {*tmp_path.rglob("*"), *log_dir().rglob("*")}
        if p.is_file()
    )
    for value in (
        FILENAME,
        TITLE,
        "Synthetic OCR Canary",
        "SYNTHETIC-ORIGINAL-CANARY",
        INVALID,
        KEY.decode(),
        KEY.hex(),
    ):
        assert value not in caplog.text and value.encode() not in output


def test_raw_disconnect_does_not_spool(vault, tmp_path: Path):
    app, _ = vault
    doc_id = _seed(app)
    sent = []
    path = f"{DOCS}/{doc_id}/raw"

    async def receive():
        pytest.fail("ASGI 2.4 stream does not read the request")

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body":
            raise OSError("synthetic client disconnected")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "root_path": "",
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=5))
    assert sent[0]["status"] == 200
    assert Headers(raw=sent[0]["headers"])["cache-control"] == "no-store"
    assert len(sent) == 2 and 0 < len(sent[1]["body"]) <= 65536
    assert not {p.name for p in tmp_path.iterdir()} - {
        "docs.db",
        "docs.db-wal",
        "docs.db-shm",
        "state",
    }


@pytest.mark.parametrize(
    "values",
    [
        ["*"],
        ['W/"v2"'],
        ['"v02"'],
        ['"v2", "v3"'],
        ['"v2"', '"v2"'],
        ['"v9223372036854775808"'],
    ],
)
def test_if_match_requires_one_strong_version(vault, values):
    _, client = vault
    response = client.delete(
        f"{DOCS}/{MISSING}", headers=[("If-Match", value) for value in values]
    )
    _error(response, 422, "invalid_version")


def test_corrupted_metadata_refuses_list_detail_and_text(vault, tmp_path):
    app, client = vault
    doc_id = _seed(app)
    with closing(sqlite3.connect(tmp_path / "docs.db")) as db, db:
        db.execute(
            "UPDATE documents SET metadata_ciphertext=zeroblob(length(metadata_ciphertext)) WHERE id=?",
            (doc_id,),
        )
    path = f"{DOCS}/{doc_id}"
    for url in (
        DOCS,
        f"{DOCS}?q=quartz",
        path,
        f"{path}/text",
        f"{TAX}/2025",
        f"{TAX}/2025/export",
    ):
        response = client.get(url)
        _error(response, 503, "vault_corrupted")
        assert TITLE not in response.text and OCR not in response.text


def test_tax_routes_summary_export_methods_and_no_store(vault):
    app, client = vault
    doc_id = _seed(app)
    version = client.get(f"{DOCS}/{doc_id}").json()["version"]
    patched = client.patch(
        f"{DOCS}/{doc_id}",
        json={
            "expected_version": version,
            "category": "tax_receipt",
            "tax_year": 2025,
        },
    )
    assert patched.status_code == 200

    summary = client.get(f"{TAX}/2025")
    assert summary.status_code == 200
    assert summary.headers["cache-control"] == "no-store"
    body = summary.json()
    assert body["counts"] == {"included": 1, "needs_review": 0, "unassigned": 0}
    assert body["included"][0]["id"] == doc_id
    assert FILENAME not in summary.text and OCR not in summary.text

    exported = client.get(f"{TAX}/2025/export")
    assert exported.status_code == 200
    assert exported.headers["cache-control"] == "no-store"
    assert exported.headers["content-type"] == "application/zip"
    assert (
        exported.headers["content-disposition"]
        == 'attachment; filename="tax-packet-2025.zip"'
    )
    assert FILENAME.encode() not in exported.content
    assert OCR.encode() not in exported.content

    for method in ("POST", "PUT", "PATCH", "DELETE"):
        _error(client.request(method, f"{TAX}/2025"), 405, "method_not_allowed")
        _error(client.request(method, f"{TAX}/2025/export"), 405, "method_not_allowed")
    _error(client.get(f"{TAX}/1969"), 422, "invalid_tax_year")
    _error(client.get(f"{TAX}/2025/export?unknown=" + INVALID), 422, "invalid_query")
