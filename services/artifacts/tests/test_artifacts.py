import asyncio
import json
import random
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event, get_ident
from zipfile import ZipFile

import nm_svc_artifacts.app as artifacts_app
import pytest
from fastapi.testclient import TestClient
from nm_svc_artifacts import storage
from nm_svc_artifacts.app import app
from nm_svc_artifacts.page_manifest import SNIFF_BYTES, raster_type
from nm_svc_artifacts.pages import EMPTY_INDEX, PagePublisher

_FILES = "/artifacts/api/files"
_FOLDERS = "/artifacts/api/folders"
_PAGES = "/artifacts/api/pages"
_ORIGIN = "https://pages.test:10000"


@pytest.fixture
def blob_root(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", _ORIGIN)
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    monkeypatch.setenv("NM_ARTIFACTS_MAX_BYTES", "32")
    return tmp_path / "artifacts" / "blobs"


@pytest.fixture
def artifacts(blob_root):
    with TestClient(app) as client:
        yield client, blob_root


def upload(client, filename, data, *, name=None, mime="application/octet-stream"):
    response = client.post(
        _FILES,
        files={"file": (filename, data, mime)},
        data={"name": name} if name is not None else None,
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize(
    ("filename", "name", "expected"),
    [
        ("unused", "../../outside\\nested/fo\x00\x0bo\u202e.txt", "foo.txt"),
        ("../../outside.txt", None, "outside.txt"),
        ("unused", "a" * 300, "a" * 255),
        ("unused", "outside／nested∕" + "表" * 100 + ".txt", "表" * 83 + ".txt"),
    ],
)
def test_filename_is_display_only(artifacts, filename, name, expected):
    client, root = artifacts
    record = upload(client, filename, b"test", name=name)
    sha = sha256(b"test").hexdigest()
    path = root / sha[:2] / sha
    assert record["name"] == expected
    assert set(root.rglob("*")) == {path.parent, path}
    assert path.read_bytes() == b"test"
    assert not (root.parent.parent / "outside.txt").exists()


def test_limit_stops_before_remaining_chunks_and_cleans_up(artifacts):
    client, root = artifacts
    boundary = b"chunked-test"

    def body():
        yield b'--chunked-test\r\nContent-Disposition: form-data; name="file"; filename="large.txt"\r\n\r\n'
        yield b"x" * 32
        assert len(list(root.glob(".upload-*"))) == 1
        yield b"y"
        raise AssertionError("the handler kept reading after reaching the size cap")

    # TestClient buffers request bodies itself. Drive ASGI receive directly so
    # the test can tell whether the handler asks for the next chunk.
    messages = []
    chunks = iter(body())

    async def receive():
        return {"type": "http.request", "body": next(chunks), "more_body": True}

    async def send(message):
        messages.append(message)

    assert client.portal is not None
    client.portal.call(
        app,
        {
            "type": "http",
            "method": "POST",
            "path": _FILES,
            "headers": [
                (b"content-type", b"multipart/form-data; boundary=" + boundary)
            ],
            "query_string": b"",
        },
        receive,
        send,
    )
    assert messages[0]["status"] == 413
    assert b"32 byte limit" in messages[1]["body"]
    assert list(root.iterdir()) == []
    assert upload(client, "fits.txt", b"x" * 32)["size"] == 32


@pytest.mark.parametrize(
    ("filename", "mime", "kind"),
    [
        ("example.html", "text/plain; charset=utf-8", "html"),
        ("example.HTM", "text/plain; charset=utf-8", "html"),
        ("hinted", "text/plain; charset=utf-8", "text"),
        ("example.svg", "image/svg+xml", "image"),
    ],
)
def test_raw_headers(artifacts, filename, mime, kind):
    client, _ = artifacts
    record = upload(client, filename, b"hello", mime="text/html")
    assert record["kind"] == kind
    if kind == "html":
        assert record["preview_url"] == f"{_ORIGIN}/a/{record['id']}/"
    else:
        assert "preview_url" not in record
    for url, headers, status, body in (
        (record["raw_url"], {}, 200, b"hello"),
        (record["download_url"], {}, 200, b"hello"),
        (record["raw_url"], {"Range": "bytes=1-2"}, 206, b"el"),
        (record["raw_url"], {"Range": "bytes=1-2,10-11"}, 200, b"hello"),
        (record["raw_url"], {"Range": "bytes=10-11"}, 416, None),
    ):
        response = client.get(url, headers=headers)
        assert response.status_code == status
        assert response.headers.get("x-content-type-options") == "nosniff"
        assert response.headers.get("content-security-policy") == "sandbox"
        assert response.headers["accept-ranges"] == "bytes"
        if body is None:
            assert response.headers["content-type"] == "application/json"
            assert response.headers["content-range"] == "bytes */5"
            assert response.json() == {"detail": "Range not satisfiable"}
            assert "cache-control" not in response.headers
            continue
        assert response.content == body
        # Content is fixed per id, so viewer preloads are served from the cache.
        assert (
            response.headers["cache-control"] == "private, max-age=31536000, immutable"
        )
        assert response.headers["content-type"] == mime
        assert response.headers["content-length"] == str(len(body))
        assert (
            response.headers["content-disposition"]
            == f"attachment; filename*=UTF-8''{filename}"
        )


def test_raw_head_matches_get_without_body(artifacts):
    client, _ = artifacts
    record = upload(client, "notes.txt", b"hello", mime="text/plain")
    for url in (record["raw_url"], record["download_url"]):
        get = client.get(url)
        head = client.head(url)
        assert head.status_code == 200, head.text
        assert head.content == b""
        assert head.headers == get.headers


def test_generic_type_text_file_previews_as_text(artifacts):
    client, _ = artifacts
    record = upload(client, "server.log", b"started")
    assert record["kind"] == "text"
    response = client.get(record["raw_url"])
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert upload(client, "data.bin", b"x")["kind"] == "other"


def test_raw_error_headers(artifacts):
    client, _ = artifacts
    for method in ("GET", "HEAD"):
        response = client.request(method, f"{_FILES}/missing/raw")
        assert response.status_code == 404
        assert response.headers.get("x-content-type-options") == "nosniff"
        assert response.headers.get("content-security-policy") == "sandbox"
        assert "cache-control" not in response.headers


def test_shared_blob_is_deleted_after_last_record(artifacts):
    client, root = artifacts
    first = upload(client, "first.txt", b"same bytes")
    second = upload(client, "second.txt", b"same bytes")
    assert first["id"] != second["id"]
    assert first["sha256"] == second["sha256"]
    sha = first["sha256"]
    path = root / sha[:2] / sha
    assert set(root.rglob("*")) == {path.parent, path}
    batches = [client.delete(f"{_FILES}/{first['id']}").json()["id"]]
    assert client.get(first["raw_url"]).status_code == 404
    assert client.get(second["raw_url"]).content == b"same bytes"
    batches.append(client.delete(f"{_FILES}/{second['id']}").json()["id"])
    assert path.exists(), "trashed rows keep their bytes"
    for batch in batches:
        assert client.delete(f"/artifacts/api/trash/{batch}").status_code == 204
    assert not path.exists()
    with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
        assert db.execute("SELECT id FROM files").fetchall() == []
        assert db.execute("SELECT id FROM artifact_trash_batches").fetchall() == []


def test_ready_and_storage_respond_while_recovery_scans(blob_root, monkeypatch):
    started = Event()
    release = Event()
    scan = storage._scan_blobs

    def pause(*args):
        started.set()
        assert release.wait(10)
        return scan(*args)

    def probe():
        with TestClient(app) as client:
            assert client.get("/artifacts/healthz").status_code == 200
            assert client.get("/artifacts/api/files").status_code == 200
            responded.set()
            assert release.wait(10)

    responded = Event()
    monkeypatch.setattr(storage, "_scan_blobs", pause)
    with ThreadPoolExecutor(max_workers=1) as workers:
        result = workers.submit(probe)
        try:
            assert started.wait(5)
            assert responded.wait(3), (
                "health and storage must respond before the scan finishes"
            )
        finally:
            release.set()
        result.result(timeout=10)


def watch_recovery(monkeypatch):
    finished = Event()
    recover = storage.Storage.recover

    def notify(*args):
        recover(*args)
        finished.set()

    monkeypatch.setattr(storage.Storage, "recover", notify)
    return finished


def test_startup_recovery(blob_root, caplog, monkeypatch):
    with TestClient(app) as client:
        kept = upload(client, "kept.txt", b"keep me")
        missing = upload(client, "missing.txt", b"lost blob")

    sha = kept["sha256"]
    retained = blob_root / sha[:2] / sha
    missing_sha = missing["sha256"]
    (blob_root / missing_sha[:2] / missing_sha).unlink()
    temp = blob_root / ".upload-abcdefgh"
    old_stage = blob_root / (".upload-" + "0" * 32 + "-abcdefgh")
    orphan = retained.with_name(sha[:2] + "0" * 62)
    blocked = retained.with_name(sha[:2] + "1" * 62)
    unrelated = retained.with_name("notes.txt")
    for path in (temp, old_stage, orphan, blocked, unrelated):
        path.write_bytes(b"test data")

    unlink = Path.unlink

    def deny_one_unlink(path, *args, **kwargs):
        if path == blocked:
            raise PermissionError(path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_one_unlink)
    finished = watch_recovery(monkeypatch)
    with TestClient(app) as client:
        assert finished.wait(5)
        assert not temp.exists()
        assert not old_stage.exists()
        assert not orphan.exists()
        assert client.get(kept["raw_url"]).content == b"keep me"
        assert unrelated.read_bytes() == b"test data"
        response = client.get(f"{_FILES}/{missing['id']}")
        assert response.status_code == 200
        assert response.json() == missing
        message = f"Missing blob {missing_sha} for artifact {missing['id']}"
        assert [r.message for r in caplog.records].count(message) == 1


@pytest.mark.parametrize("scan_sees_publish", [True, False])
def test_uploads_survive_recovery(blob_root, monkeypatch, caplog, scan_sees_publish):
    started, finish_scan = Event(), Event()
    staged, finish_upload = Event(), Event()
    real_scan = storage._scan_blobs
    read_upload = artifacts_app.read_upload
    recovered = watch_recovery(monkeypatch)

    def pause_scan(*args):
        # Either include the new blob in physical or model its shard having
        # been visited before publication, so it must not log a missing blob.
        if scan_sees_publish:
            started.set()
            assert finish_scan.wait(10)
        scan = real_scan(*args)
        if not scan_sees_publish:
            started.set()
            assert finish_scan.wait(10)
        return scan

    async def pause_staged_upload(request, *args, **kwargs):
        if request.headers.get("x-hold-upload"):
            staged.set()
            assert await asyncio.to_thread(finish_upload.wait, 10)
        return await read_upload(request, *args, **kwargs)

    monkeypatch.setattr(storage, "_scan_blobs", pause_scan)
    monkeypatch.setattr(artifacts_app, "read_upload", pause_staged_upload)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as workers:
        try:
            assert started.wait(5)
            published = upload(client, "committed.txt", b"committed")
            pending = workers.submit(
                client.post,
                _FILES,
                files={"file": ("pending.txt", b"pending")},
                headers={"x-hold-upload": "1"},
            )
            assert staged.wait(5)
            (stage,) = blob_root.glob(".upload-*")
            finish_scan.set()
            assert recovered.wait(5)
            assert stage.is_file()
            assert client.get(published["raw_url"]).content == b"committed"
            assert not any(r.message.startswith("Missing blob") for r in caplog.records)
        finally:
            finish_scan.set()
            finish_upload.set()
        response = pending.result(timeout=5)
        assert response.status_code == 201
        assert client.get(response.json()["raw_url"]).content == b"pending"
        assert not stage.exists()


def test_recovery_queues_behind_uncommitted_upload(blob_root, monkeypatch):
    start_scan, installed, finish_upload, queued = (Event() for _ in range(4))
    digest = sha256(b"pending").hexdigest()
    blob = blob_root / digest[:2] / digest
    scan_blobs = storage._scan_blobs
    install_blob = storage.Storage.install_blob
    recovered = watch_recovery(monkeypatch)
    submit = ThreadPoolExecutor.submit

    def scan_after_install(*args):
        assert start_scan.wait(10)
        scan = scan_blobs(*args)
        physical, _, _ = scan
        assert digest in physical
        return scan

    def pause_install(self, file, sha):
        install_blob(self, file, sha)
        installed.set()
        assert finish_upload.wait(10)

    def watch_submit(self, fn, *args, **kwargs):
        future = submit(self, fn, *args, **kwargs)
        if getattr(fn, "__func__", None) is storage.Storage.recover:
            queued.set()
        return future

    monkeypatch.setattr(storage, "_scan_blobs", scan_after_install)
    monkeypatch.setattr(storage.Storage, "install_blob", pause_install)
    monkeypatch.setattr(ThreadPoolExecutor, "submit", watch_submit)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(upload, client, "pending.txt", b"pending")
        try:
            assert installed.wait(5)
            assert blob.is_file()
            start_scan.set()
            assert queued.wait(5)
            # The scan saw the uncommitted blob, but the reference read and
            # cleanup cannot run until publication frees the storage worker.
            assert not recovered.is_set()
        finally:
            finish_upload.set()
            start_scan.set()
        published = pending.result(timeout=5)
        assert recovered.wait(5)
        response = client.get(published["raw_url"])
        assert response.status_code == 200
        assert response.content == b"pending"


@pytest.mark.parametrize("linked_shard", [False, True], ids=["real", "linked"])
def test_recovery_reports_missing_blob_after_failed_repair(
    blob_root, tmp_path, monkeypatch, caplog, linked_shard
):
    with TestClient(app) as client:
        original = upload(client, "original.txt", b"missing")
    digest = original["sha256"]
    blob = blob_root / digest[:2] / digest
    blob.unlink()
    if linked_shard:
        shard_target = tmp_path / "linked-shard"
        shard_target.mkdir()
        blob.parent.rmdir()
        blob.parent.symlink_to(shard_target)
    installed, scanned = Event(), Event()
    scan_blobs = storage._scan_blobs
    sync_dir = storage._sync_dir
    recovered = watch_recovery(monkeypatch)

    def scan_during_repair(*args):
        assert installed.wait(10)
        scan = scan_blobs(*args)
        physical, aliases, _ = scan
        assert digest in (aliases if linked_shard else physical)
        scanned.set()
        return scan

    def fail_repair(path):
        if path == blob.parent:
            installed.set()
            assert scanned.wait(10)
            raise OSError("repair directory sync failed")
        sync_dir(path)

    monkeypatch.setattr(storage, "_scan_blobs", scan_during_repair)
    monkeypatch.setattr(storage, "_sync_dir", fail_repair)
    with TestClient(app) as client:
        try:
            with pytest.raises(OSError, match="repair directory sync failed"):
                upload(client, "repair.txt", b"missing")
            assert recovered.wait(5)
            assert not blob.exists()
            assert client.get(f"{_FILES}/{original['id']}").json() == original
            message = f"Missing blob {digest} for artifact {original['id']}"
            assert message in caplog.messages
        finally:
            installed.set()
            scanned.set()


def test_shutdown_stops_recovery_before_cleanup(blob_root, monkeypatch, caplog):
    blob_root.mkdir(parents=True)
    abandoned = blob_root / ".upload-abcdefgh"
    abandoned.touch()

    async def exercise():
        loop = asyncio.get_running_loop()
        scanned, stopped, exiting = (asyncio.Event() for _ in range(3))
        release, exited = Event(), Event()
        real_scan = storage._scan_blobs

        def pause_scan(root, prefix, stop):
            try:
                scan = real_scan(root, prefix, stop)
                loop.call_soon_threadsafe(scanned.set)
                assert stop.wait(10), "shutdown must signal recovery to stop"
                loop.call_soon_threadsafe(stopped.set)
                assert release.wait(10)
                return scan
            finally:
                exited.set()

        async def serve():
            async with artifacts_app.lifespan(artifacts_app.api):
                await asyncio.wait_for(exiting.wait(), 10)

        monkeypatch.setattr(storage, "_scan_blobs", pause_scan)
        task = asyncio.create_task(serve())
        try:
            await asyncio.wait_for(scanned.wait(), 5)
            exiting.set()
            await asyncio.wait_for(stopped.wait(), 5)
            responsive = asyncio.Event()
            loop.call_soon(responsive.set)
            await asyncio.wait_for(responsive.wait(), 5)
            assert not exited.is_set(), "shutdown blocked the loop on the scanner"
            assert not task.done(), "lifespan returned before the scanner exited"
        finally:
            exiting.set()
            release.set()
            await asyncio.wait_for(task, 10)

    asyncio.run(exercise())
    assert abandoned.is_file()
    assert not any(r.levelname == "ERROR" for r in caplog.records)


def test_cancelling_lifespan_during_recovery_drains_storage_before_close(
    blob_root, monkeypatch, caplog
):
    async def exercise():
        loop = asyncio.get_running_loop()
        retiring, close_queued, exiting = (asyncio.Event() for _ in range(3))
        release, retired = Event(), Event()
        order = []
        recover = storage.Storage.recover
        submit = ThreadPoolExecutor.submit

        def pause_recovery(store, scan, stop):
            loop.call_soon_threadsafe(retiring.set)
            try:
                assert release.wait(10)
                assert stop.is_set()
                recover(store, scan, stop)
                order.append(("recovery exited", get_ident()))
            finally:
                retired.set()

        def watch_submit(executor, fn, *args, **kwargs):
            future = submit(executor, fn, *args, **kwargs)
            if getattr(fn, "__func__", None) is ExitStack.close:
                loop.call_soon_threadsafe(close_queued.set)
            return future

        @contextmanager
        def watch_close(db):
            order.append(("opened", get_ident()))
            with closing(db):
                yield db
            order.append(("closed", get_ident()))

        async def serve():
            async with artifacts_app.lifespan(artifacts_app.api):
                await asyncio.wait_for(exiting.wait(), 10)

        monkeypatch.setattr(storage.Storage, "recover", pause_recovery)
        monkeypatch.setattr(ThreadPoolExecutor, "submit", watch_submit)
        monkeypatch.setattr(artifacts_app, "closing", watch_close)
        task = asyncio.create_task(serve())
        try:
            await asyncio.wait_for(retiring.wait(), 5)
            exiting.set()
            task.cancel()
            await asyncio.wait_for(close_queued.wait(), 5)
            # Cancel again with close queued behind the gated recovery job.
            task.cancel()
            responsive = asyncio.Event()
            loop.call_soon(responsive.set)
            await asyncio.wait_for(responsive.wait(), 5)
            assert not retired.is_set(), "cancellation blocked the loop on the worker"
            assert not task.done(), "lifespan returned before storage closed"
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)

        worker = order[0][1]
        assert worker != get_ident()
        assert order == [
            ("opened", worker),
            ("recovery exited", worker),
            ("closed", worker),
        ]

    asyncio.run(exercise())
    assert not any(r.levelname == "ERROR" for r in caplog.records)


def create_folder(client, name, parent_id=None):
    response = client.post(_FOLDERS, json={"name": name, "parent_id": parent_id})
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize(
    "name",
    [
        "",
        "a" * 101,
        "a/b",
        " leading",
        "trailing ",
        ".",
        "..",
        "a\x00b",
        "a\x85b",
        "a\u202eb",
    ],
)
def test_folder_name_validation(artifacts, name):
    client, _ = artifacts
    assert client.post(_FOLDERS, json={"name": name}).status_code == 422
    folder = create_folder(client, "é" * 100)
    assert (
        client.patch(f"{_FOLDERS}/{folder['id']}", json={"name": name}).status_code
        == 422
    )
    assert client.get(_FILES, params={"folder": ""}).json()["folders"] == [folder]


def test_folder_conflicts_and_moves(artifacts):
    client, _ = artifacts
    parent = create_folder(client, "boxes")
    url = f"{_FOLDERS}/{parent['id']}"
    child = create_folder(client, "boxes", parent["id"])
    assert client.post(_FOLDERS, json={"name": "boxes"}).status_code == 409
    create_folder(client, "caf\u00e9")
    nfd = client.post(_FOLDERS, json={"name": "cafe\u0301"})
    assert nfd.status_code == 409, "NFD name duplicates its NFC sibling"
    for target in (parent, child):
        assert client.patch(url, json={"parent_id": target["id"]}).status_code == 409
    child_url = f"{_FOLDERS}/{child['id']}"
    assert client.patch(child_url, json={"parent_id": None}).status_code == 409
    renamed = client.patch(child_url, json={"name": "archive", "parent_id": None})
    assert renamed.status_code == 200
    assert renamed.json() == {**child, "name": "archive", "parent_id": None}
    assert client.delete(url).status_code == 200


def test_exclude_drops_a_folder_subtree_from_listings(artifacts):
    client, _ = artifacts
    scratch = create_folder(client, "scratch")
    parent = scratch["id"]
    for name in "mab":
        parent = create_folder(client, name, parent)["id"]
    for folder in (scratch["id"], parent):
        response = client.post(
            _FILES, params={"folder": folder}, files={"file": ("s", b"s")}
        )
        assert response.status_code == 201
    kept = [upload(client, "two", b"2"), upload(client, "one", b"1")][::-1]
    listing = client.get(_FILES, params={"exclude": scratch["id"]}).json()
    assert (listing["items"], listing["total"]) == (kept, 2)
    everywhere = {"everywhere": "1", "q": "s", "exclude": scratch["id"]}
    assert client.get(_FILES, params=everywhere).json()["total"] == 0

    gone = create_folder(client, "gone")
    assert client.delete(f"{_FOLDERS}/{gone['id']}").status_code == 200
    for exclude in ("0" * 32, gone["id"]):
        response = client.get(_FILES, params={"exclude": exclude})
        assert response.status_code == 404
        assert response.json() == {"detail": "Folder not found"}


def test_exclude_page_without_total_keeps_order_and_visibility(artifacts):
    client, _ = artifacts
    scratch = create_folder(client, "scratch")
    child = create_folder(client, "child", scratch["id"])
    nested = create_folder(client, "nested", child["id"])
    older = upload(client, "older", b"1")
    newer = upload(client, "newer", b"2")
    for folder in (scratch, nested):
        assert (
            client.post(
                _FILES,
                params={"folder": folder["id"]},
                files={"file": ("hidden", b"3")},
            ).status_code
            == 201
        )
    deleted = upload(client, "deleted", b"4")
    assert client.delete(f"{_FILES}/{deleted['id']}").status_code == 200

    for offset, items in enumerate(([newer], [older], [])):
        params = {"exclude": scratch["id"], "limit": 1, "offset": offset}
        counted = client.get(_FILES, params=params).json()
        assert (counted["items"], counted["total"]) == (items, 2)
        page = client.get(_FILES, params={**params, "include_total": "0"}).json()
        assert page == {**counted, "total": None}


def test_publishable_search_lists_only_page_sources_everywhere(artifacts):
    client, _ = artifacts
    nested = create_folder(client, "deep")
    for name in ["a.HTML", "b.htm", "c.Zip", "d.html.txt", "e.zipx", "f.h%m"]:
        upload(client, name, b"x")
    response = client.post(
        _FILES, params={"folder": nested["id"]}, files={"file": ("g.html", b"x")}
    )
    assert response.status_code == 201
    params = {"everywhere": "1", "publishable": "1"}
    found = client.get(_FILES, params=params).json()
    names = [item["name"] for item in found["items"]]
    assert names == ["g.html", "c.Zip", "b.htm", "a.HTML"]
    assert found["total"] == 4
    assert found["items"][0]["folder_path"] == [{"id": nested["id"], "name": "deep"}]
    query = client.get(_FILES, params={**params, "q": "B"}).json()
    assert [item["name"] for item in query["items"]] == ["b.htm"]
    assert client.get(_FILES, params={**params, "publishable": "0"}).status_code == 422


@pytest.mark.parametrize("extra_columns", [False, True], ids=["current", "additive"])
def test_upload_and_move_between_folders(artifacts, extra_columns):
    client, root = artifacts
    if extra_columns:
        with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
            db.executescript("""
                ALTER TABLE folders ADD COLUMN future_field TEXT DEFAULT 'internal';
                ALTER TABLE files ADD COLUMN future_field TEXT DEFAULT 'internal';
            """)
    parent = create_folder(client, "docs")
    child = create_folder(client, "drafts", parent["id"])
    folder_id = child["id"]
    folder_url = f"{_FOLDERS}/{folder_id}"
    file = upload(client, "report.txt", b"first")
    response = client.post(
        _FILES, params={"folder": folder_id}, files={"file": ("report2.txt", b"second")}
    )
    assert response.status_code == 201
    nested = response.json()
    assert nested["folder_id"] == folder_id
    assert client.get(f"{_FILES}/{nested['id']}").json() == nested
    assert client.patch(folder_url, json={"name": child["name"]}).json() == child
    assert client.get(_FILES, params={"folder": parent["id"]}).json()["folders"] == [
        child
    ]
    path = [{"id": folder["id"], "name": folder["name"]} for folder in (parent, child)]
    scoped = client.get(_FILES, params={"folder": folder_id, "q": "REPORT"}).json()
    assert scoped == {
        "folders": [],
        "path": path,
        "items": [nested],
        "total": 1,
        "limit": 50,
        "offset": 0,
    }
    assert client.get(_FILES, params={"folder": "", "q": "report"}).json()["items"] == [
        file
    ]
    assert client.get(_FILES, params={"limit": 1}).json()["items"] == [nested]
    everywhere = client.get(
        _FILES,
        params={"folder": folder_id, "everywhere": "1", "q": "report", "limit": 1},
    ).json()
    assert everywhere["items"] == [{**nested, "folder_path": path}]
    assert everywhere["total"] == 2
    blobs = set(root.rglob("*"))
    response = client.patch(f"{_FILES}/{file['id']}", json={"folder_id": folder_id})
    assert response.status_code == 200
    assert response.json() == {**file, "folder_id": folder_id}
    assert client.get(
        _FILES, params={"folder": folder_id, "limit": 1, "offset": 1}
    ).json()["items"] == [response.json()]
    for item in (file, nested):
        moved = client.patch(f"{_FILES}/{item['id']}", json={"folder_id": None})
        assert moved.status_code == 200
        assert moved.json()["folder_id"] is None
    assert set(root.rglob("*")) == blobs
    assert client.delete(folder_url).status_code == 200
    assert (
        client.post(
            _FILES,
            params={"folder": folder_id},
            files={"file": ("missing.txt", b"third")},
        ).status_code
        == 404
    )
    assert set(root.rglob("*")) == blobs
    file_url = f"{_FILES}/{nested['id']}"
    batch = client.delete(file_url).json()["id"]
    assert client.get(file_url).status_code == 404
    assert client.delete(f"/artifacts/api/trash/{batch}").status_code == 204
    assert not (root / nested["sha256"][:2] / nested["sha256"]).exists()


def test_startup_migrates_old_artifacts_in_place(blob_root):
    data = b"legacy"
    digest = sha256(data).hexdigest()
    blob = blob_root / digest[:2] / digest
    blob.parent.mkdir(parents=True)
    blob.write_bytes(data)
    records = [
        ("a" * 32, "old.txt", "text/plain", len(data), digest, "2026-01-01T00:00:00Z"),
        (
            "b" * 32,
            "older.txt",
            "text/plain",
            len(data),
            digest,
            "2026-01-01T00:00:00Z",
        ),
    ]
    with closing(sqlite3.connect(blob_root.parent / "artifacts.db")) as db, db:
        db.execute("""CREATE TABLE files (id TEXT PRIMARY KEY, name TEXT NOT NULL,
            mime TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        db.execute("CREATE INDEX files_sha256 ON files (sha256)")
        db.executemany(
            "INSERT INTO files (id, name, mime, size, sha256, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            records,
        )

    for _ in range(2):
        with TestClient(app) as client:
            response = client.get(_FILES, params={"folder": ""})
            assert response.status_code == 200
            listing = response.json()
            assert listing["total"] == len(records)
            for artifact, record in zip(
                listing["items"], reversed(records), strict=True
            ):
                assert (
                    tuple(
                        artifact[key]
                        for key in (
                            "id",
                            "name",
                            "mime",
                            "size",
                            "sha256",
                            "created_at",
                        )
                    )
                    == record
                )
                assert artifact["folder_id"] is None
                assert client.get(artifact["raw_url"]).content == data


def page_zip(*entries):
    file = BytesIO()
    with ZipFile(file, "w") as archive:
        for path, body in entries:
            archive.writestr(path, body)
    return "bundle.zip", file.getvalue()


def page_token(root, page_id):
    with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
        return db.execute(
            """SELECT s.token FROM pages p JOIN page_snapshots s ON s.id = p.current_snapshot_id
               WHERE p.id = ?""",
            (page_id,),
        ).fetchone()[0]


def snapshot_bytes(root, token):
    with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
        return {
            path: (root / digest[:2] / digest).read_bytes()
            for path, digest in db.execute(
                """SELECT a.path, a.sha256 FROM page_assets a JOIN page_snapshots s
                   ON a.snapshot_id = s.id WHERE s.token = ?""",
                (token,),
            )
        }


_NO_METADATA = {
    "subtitle": None,
    "kind": None,
    "tags": [],
    "duration_sec": None,
    "reading_time_min": None,
    "author": None,
    "source_ticket": None,
    "cover_url": None,
    "series": None,
}
_SERIES = {"slug": "linear-algebra", "title": "Linear algebra", "position": 2}
_PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 24 + b"\0\0\0\0IEND\xaeB`\x82"
_JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 24 + b"\xff\xd9"


def manifest(**fields):
    return json.dumps({"schema": 1} | fields).encode()


def test_page_json_metadata_cover_and_replace(artifacts):
    client, root = artifacts
    response = client.post(
        _PAGES,
        files={
            "file": page_zip(
                ("index.html", b"lesson"),
                ("poster.png", _PNG),
                (
                    "page.json",
                    manifest(
                        title=" Shear Proof ",
                        subtitle="A visual proof",
                        kind="video",
                        cover="poster.png",
                        tags=["Geometry", "manim", "MANIM"],
                        duration_sec=245,
                        reading_time_min=4,
                        author="zeta/math-tutor",
                        source_ticket="NM-105",
                        series=_SERIES,
                    ),
                ),
            )
        },
    )
    assert response.status_code == 201, response.text
    page = response.json()
    id = page["id"]
    token = page_token(root, id)
    assert token not in response.text
    assert page["cover_url"].startswith(f"{_PAGES}/{id}/cover?v=")
    assert {k: v for k, v in page.items() if k in _NO_METADATA or k == "title"} == {
        "title": "Shear Proof",
        "subtitle": "A visual proof",
        "kind": "video",
        "tags": ["geometry", "manim"],
        "duration_sec": 245,
        "reading_time_min": 4,
        "author": "zeta/math-tutor",
        "source_ticket": "NM-105",
        "cover_url": page["cover_url"],
        "series": _SERIES,
    }
    assert client.get(_PAGES).json() == [page]
    assert client.get(f"{_PAGES}/{id}").json() == page

    cover = client.get(page["cover_url"])
    assert cover.status_code == 200 and cover.content == _PNG
    assert token not in cover.text and token not in str(cover.headers)
    assert cover.headers["content-type"] == "image/png"
    assert cover.headers["content-security-policy"] == "sandbox"
    assert cover.headers["x-content-type-options"] == "nosniff"
    assert cover.headers["cache-control"] == "private, max-age=86400"
    assert cover.headers["etag"] == f'"{sha256(_PNG).hexdigest()}"'

    # Replace swaps cover and metadata together; a page.json title renames the page.
    replaced = client.put(
        f"{_PAGES}/{id}",
        files={
            "file": page_zip(
                ("index.html", b"v2"),
                ("art/cover.JPG", _JPEG),
                (
                    "page.json",
                    manifest(
                        title="Second",
                        cover="art/cover.JPG",
                        series={"slug": "calculus", "title": "Calc", "position": 1},
                    ),
                ),
            )
        },
    )
    assert replaced.status_code == 200, replaced.text
    second = replaced.json()
    assert second["title"] == "Second" and second["cover_url"] != page["cover_url"]
    assert second["series"] == {"slug": "calculus", "title": "Calc", "position": 1}
    assert client.get(f"{_PAGES}/{id}").json()["series"] == second["series"]
    assert {k: second[k] for k in _NO_METADATA if k not in ("cover_url", "series")} == {
        k: v for k, v in _NO_METADATA.items() if k not in ("cover_url", "series")
    }
    cover = client.get(second["cover_url"])
    assert cover.content == _JPEG and cover.headers["content-type"] == "image/jpeg"

    # A bundle without page.json clears metadata and keeps the title.
    plain = client.put(f"{_PAGES}/{id}", files={"file": ("x.html", b"plain")})
    assert plain.json() == second | _NO_METADATA | {
        "updated_at": plain.json()["updated_at"],
        "size": 5,
        "file_count": 1,
        "version": 3,
    }
    assert client.get(f"{_PAGES}/{id}/cover").status_code == 404
    assert client.get(f"{_PAGES}/missing/cover").status_code == 404


def test_explicit_title_wins_over_page_json(artifacts):
    client, _ = artifacts
    files = {
        "file": page_zip(
            ("index.html", b"<title>T</title>"), ("page.json", manifest(title="M"))
        )
    }
    explicit = client.post(_PAGES, data={"title": "Explicit"}, files=files)
    assert explicit.json()["title"] == "Explicit"
    assert client.post(_PAGES, files=files).json()["title"] == "M"


def test_source_publication_title_fallback(artifacts):
    # An explicit title wins, then the page.json title, then the source name without .html.
    client, _ = artifacts

    def folder(name, *files):
        id = client.post(_FOLDERS, json={"name": name}).json()["id"]
        for filename, data in files:
            file = upload(client, filename, data)["id"]
            assert (
                client.patch(f"{_FILES}/{file}", json={"folder_id": id}).status_code
                == 200
            )
        return id

    cases = [
        (
            "from-artifact",
            {"artifact_id": upload(client, "notes-on-heaps.HTML", b"x")["id"]},
            "notes-on-heaps",
        ),
        (
            "from-folder",
            {"folder_id": folder("graph-course", ("index.html", b"x"))},
            "graph-course",
        ),
        (
            "from-folder",
            {
                "folder_id": folder(
                    "named", ("index.html", b"x"), ("page.json", manifest(title="M"))
                )
            },
            "M",
        ),
    ]
    for form, payload, expected in cases:
        derived = client.post(f"{_PAGES}/{form}", json=payload)
        assert derived.status_code == 201, derived.text
        assert derived.json()["title"] == expected
        assert (
            client.post(f"{_PAGES}/{form}", json=payload | {"title": "E"}).json()[
                "title"
            ]
            == "E"
        )


@pytest.mark.parametrize(
    ("entries", "detail"),
    [
        ((("page.json", manifest(cover="evil.svg")), ("evil.svg", b"<svg/>")), ".png"),
        (
            (("page.json", manifest(cover="fake.png")), ("fake.png", b"<html>")),
            "not image/png",
        ),
        (
            (("page.json", manifest(cover="cut.png")), ("cut.png", _PNG[:-12])),
            "image end marker (cut off",
        ),
        (
            (("page.json", manifest(cover="cut.jpg")), ("cut.jpg", _JPEG[:-2])),
            "image end marker (cut off",
        ),
        ((("page.json", manifest(cover="../secret.png")),), "relative path"),
        ((("page.json", manifest(cover="/poster.png")),), "relative path"),
        ((("page.json", manifest(cover="gone.png")),), "not in the bundle"),
        (
            (("page.json", manifest(cover="a" * 300 + ".png")),),
            f"cover {'a' * 64!r} is not in the bundle",
        ),
        ((("page.json", manifest(extra=1)),), "unknown key 'extra'"),
        ((("page.json", manifest(kind="movie")),), "kind must be one of"),
        ((("page.json", manifest(tags=[f"t{i}" for i in range(13)])),), "at most 12"),
        ((("page.json", manifest(tags=["no spaces"])),), "must match"),
        ((("page.json", manifest(duration_sec=True)),), "duration_sec"),
        ((("page.json", manifest(reading_time_min=601)),), "reading_time_min"),
        ((("page.json", manifest(subtitle="x" * 301)),), "at most 300"),
        ((("page.json", manifest(title="  ")),), "must not be empty"),
        ((("page.json", json.dumps({"title": "x"}).encode()),), "schema must be 1"),
        ((("page.json", b"{not json"),), "invalid JSON"),
        (
            (("page.json", b'{"schema":1,"duration_sec":1' + b"0" * 5000 + b"}"),),
            "invalid JSON",
        ),
        ((("page.json", manifest(author="x" * 70_000)),), "exceeds 65536 bytes"),
        *(
            ((("page.json", manifest(series=_SERIES | change)),), detail)
            for change, detail in [
                ({"slug": "Linear Algebra"}, "series slug must match"),
                ({"slug": "-x"}, "series slug must match"),
                ({"title": " "}, "series title must not be empty"),
                ({"title": "x" * 201}, "series title must be at most 200"),
                ({"position": "1"}, "series position must be an integer"),
                ({"position": True}, "series position must be an integer"),
                ({"position": 0}, "series position must be an integer from 1 to 999"),
                ({"position": 1000}, "series position must be an integer"),
                ({"extra": 1}, "series must be an object with exactly"),
            ]
        ),
        ((("page.json", manifest(series="algebra")),), "series must be an object"),
    ],
)
def test_page_json_rejects_invalid_manifests(artifacts, entries, detail):
    client, root = artifacts
    response = client.post(
        _PAGES, files={"file": page_zip(("index.html", b"x"), *entries)}
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"].startswith("page.json: ")
    assert detail in response.json()["detail"]
    assert client.get(_PAGES).json() == []
    assert list(root.glob("*/*")) == []


def _ftyp(major, *compatible):
    body = major + b"\0\0\0\0" + b"".join(compatible)
    return (8 + len(body)).to_bytes(4, "big") + b"ftyp" + body + b"\0" * 8


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (_PNG, "image/png"),
        (_ftyp(b"avif", b"mif1", b"miaf"), "image/avif"),
        (_ftyp(b"mif1", b"miaf", b"MA1B", b"avif"), "image/avif"),
        (_ftyp(b"mif1", b"heic"), None),
        (b"<html>", None),
    ],
)
def test_raster_type_sniffs_cover_magic(head, expected):
    assert raster_type(head[:SNIFF_BYTES]) == expected


def test_multipart_publication_replaces_and_revokes(artifacts):
    client, root = artifacts
    response = client.post(
        _PAGES, data={"title": "report"}, files={"file": ("report.htm", b"first")}
    )
    assert response.status_code == 201, response.text
    page = response.json()
    id = page["id"]
    url = f"{_PAGES}/{id}"
    token = page_token(root, id)
    assert page == {
        "id": id,
        "url": f"{_ORIGIN}/p/{id}/",
        "title": "report",
        "created_at": page["created_at"],
        "updated_at": page["updated_at"],
        "size": 5,
        "file_count": 1,
        "last_opened_at": None,
        "done_at": None,
        "progress": None,
        "version": 1,
        **_NO_METADATA,
    }
    assert token not in response.text
    assert snapshot_bytes(root, token) == {"index.html": b"first"}
    assert client.get(_FILES).json()["items"] == []
    assert client.get(f"/s/{token}/").status_code == 404
    assert client.put(url, files={"file": ("same.html", b"first")}).status_code == 200
    next_token = page_token(root, id)
    assert next_token != token and snapshot_bytes(root, token) == {}
    assert snapshot_bytes(root, next_token) == {"index.html": b"first"}

    bundle = page_zip(("index.html", b"second"), ("assets/app.js", b"js"))
    response = client.put(url, files={"file": bundle})
    assert response.status_code == 200, response.text
    new_token = page_token(root, id)
    assert new_token not in response.text
    assert response.json() == page | {
        "updated_at": response.json()["updated_at"],
        "size": 8,
        "file_count": 2,
        "version": 3,
    }
    assert snapshot_bytes(root, next_token) == {}
    assert snapshot_bytes(root, new_token) == {
        "index.html": b"second",
        "assets/app.js": b"js",
    }
    assert client.get(url).json() == response.json()
    assert client.get(_PAGES).json() == [response.json()]
    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == client.delete(url).status_code == 404
    assert client.get(_PAGES).json() == []
    assert snapshot_bytes(root, new_token) == {}
    assert list(root.glob("*/*")) == []


@pytest.mark.parametrize(
    ("filename", "data", "expected"),
    [
        ("report.HTML", b"html", "report"),
        ("report.HtM", b"htm", "report"),
        ("report.ZIP", page_zip(("index.html", b"zip"))[1], "report"),
        (".html", b"html", ".html"),
        # A <title> names the page before the file name does.
        (
            "notes.html",
            b"<!doctype html><head><title>\n Scratch  &amp; notes </title>",
            "Scratch & notes",
        ),
        ("notes.html", b"<title> </title><h1>x</h1>", "notes"),
        ("notes.html", b"<svg><title>icon</title></svg><title>later</title>", "later"),
        ("notes.html", b"<title>a</title><title>b</title>", "a"),
        ("long.html", b"<title>" + b"a" * 300 + b"</title>", "a" * 200),
        ("site.zip", page_zip(("index.html", b"<title>Site</title>"))[1], "Site"),
    ],
)
def test_multipart_publication_default_title(artifacts, filename, data, expected):
    client, _ = artifacts
    response = client.post(_PAGES, files={"file": (filename, data)})
    assert response.status_code == 201, response.text
    assert response.json()["title"] == expected
    assert client.get(_FILES).json()["items"] == []


@pytest.mark.parametrize("blank", [b"", b" \r\n\t "])
def test_blank_index_html_is_refused_with_a_fix(artifacts, blank):
    client, _ = artifacts
    for upload_ in (("empty.html", blank), page_zip(("index.html", blank))):
        response = client.post(_PAGES, files={"file": upload_})
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == EMPTY_INDEX
    assert client.get(_PAGES).json() == []


def test_publish_and_replace_from_sources_survive_source_move_and_delete(artifacts):
    client, root = artifacts
    zip_data = page_zip(("index.html", b"zip"), ("app.js", b"js"))
    response = client.post(_PAGES, files={"file": zip_data})
    assert response.status_code == 201, response.text
    uploaded = response.json()
    assert uploaded["title"] == "bundle"
    artifact_source = upload(client, "source.html", b"artifact")
    folder = client.post(_FOLDERS, json={"name": "site"}).json()["id"]
    file = upload(client, "index.html", b"folder")
    file_url = f"{_FILES}/{file['id']}"
    assert client.patch(file_url, json={"folder_id": folder}).status_code == 200
    sources = {
        "from-artifact": (
            {"artifact_id": artifact_source["id"]},
            {"index.html": b"artifact"},
        ),
        "from-folder": ({"folder_id": folder}, {"index.html": b"folder"}),
    }
    for form, (payload, tree) in sources.items():
        created = client.post(f"{_PAGES}/{form}", json=payload | {"title": form})
        assert created.status_code == 201, created.text
        token = page_token(root, created.json()["id"])
        assert token not in created.text
        assert snapshot_bytes(root, token) == tree
        old = page_token(root, uploaded["id"])
        replaced = client.put(f"{_PAGES}/{uploaded['id']}/{form}", json=payload)
        assert replaced.status_code == 200, replaced.text
        new = page_token(root, uploaded["id"])
        assert new not in replaced.text
        assert replaced.json()["url"] == uploaded["url"]
        assert snapshot_bytes(root, old) == {}
        assert snapshot_bytes(root, new) == tree

    assert client.patch(file_url, json={"folder_id": None}).status_code == 200
    assert client.delete(f"{_FOLDERS}/{folder}").status_code == 200
    assert client.delete(file_url).status_code == 200
    assert client.delete(f"{_FILES}/{artifact_source['id']}").status_code == 200
    for page in client.get(_PAGES).json():
        expected = b"artifact" if page["title"] == "from-artifact" else b"folder"
        assert (
            snapshot_bytes(root, page_token(root, page["id"]))["index.html"] == expected
        )


def test_publication_failure_preserves_pointer_token_and_bytes(artifacts):
    client, root = artifacts
    id = client.post(_PAGES, files={"file": ("old.html", b"old")}).json()["id"]
    url = f"{_PAGES}/{id}"
    facts = client.get(url).json()
    old_token = page_token(root, id)
    invalid = page_zip(("index.html", b"new"), ("last.html", b"<base href='/'>"))
    assert client.put(url, files={"file": invalid}).status_code == 422
    assert client.post(_PAGES, files={"file": invalid}).status_code == 422
    assert (
        client.put(f"{url}/from-artifact", json={"artifact_id": "missing"}).status_code
        == 404
    )
    assert (
        client.put(f"{url}/from-folder", json={"folder_id": "missing"}).status_code
        == 404
    )
    with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
        db.executescript("""
            CREATE TABLE reject_commit (id REFERENCES page_snapshots(id) DEFERRABLE INITIALLY DEFERRED);
            CREATE TRIGGER reject_replacement AFTER UPDATE ON pages
            BEGIN INSERT INTO reject_commit (id) VALUES ('missing'); END;
            CREATE TRIGGER reject_page AFTER INSERT ON pages
            BEGIN INSERT INTO reject_commit (id) VALUES ('missing'); END;
            CREATE TRIGGER reject_preview AFTER INSERT ON artifact_previews
            BEGIN INSERT INTO reject_commit (id) VALUES ('missing'); END;
        """)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        client.put(url, files={"file": ("new.html", b"new")})
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        client.post(_FILES, files={"file": ("new.html", b"new")})
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        client.post(_PAGES, files={"file": ("new.html", b"new")})
    assert client.get(_PAGES).json() == [facts]
    assert page_token(root, id) == old_token
    assert snapshot_bytes(root, old_token) == {"index.html": b"old"}
    assert client.get(_FILES).json()["items"] == []
    assert [blob.read_bytes() for blob in root.glob("*/*")] == [b"old"]


def test_concurrent_replacements_serialize_through_api(artifacts):
    client, root = artifacts
    page = client.post(_PAGES, files={"file": ("old.html", b"old")}).json()
    id = page["id"]
    url = f"{_PAGES}/{id}"
    old = page_token(root, id)
    with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
        (old_id,) = db.execute(
            "SELECT current_snapshot_id FROM pages WHERE id = ?", (id,)
        ).fetchone()
        db.executescript("""
            CREATE TABLE replacements (old_id TEXT, new_id TEXT);
            CREATE TRIGGER audit AFTER UPDATE OF current_snapshot_id ON pages BEGIN
                INSERT INTO replacements (old_id, new_id)
                VALUES (OLD.current_snapshot_id, NEW.current_snapshot_id);
            END;
        """)
    barrier = Barrier(2, timeout=5)

    def replace(bundle):
        barrier.wait()
        response = client.put(url, files={"file": bundle})
        assert response.status_code == 200, response.text
        assert response.json()["url"] == page["url"]
        return response.json()["file_count"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                replace,
                [
                    ("first.html", b"first"),
                    page_zip(("index.html", b"second"), ("app.js", b"js")),
                ],
                timeout=10,
            )
        )
    assert results == [1, 2]
    with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
        (before, middle), (after, final) = db.execute(
            "SELECT old_id, new_id FROM replacements ORDER BY rowid"
        ).fetchall()
    assert before == old_id and middle == after and len({old_id, middle, final}) == 3
    # Both earlier versions stay in history, but the token a reader had no longer opens.
    assert [v["current"] for v in client.get(f"{url}/versions").json()] == [
        True,
        False,
        False,
    ]
    assert snapshot_bytes(root, old) == {}
    assert snapshot_bytes(root, page_token(root, id)) in (
        {"index.html": b"first"},
        {"index.html": b"second", "app.js": b"js"},
    )


def test_publication_multipart_bounds_and_shape(artifacts, monkeypatch):
    client, root = artifacts
    monkeypatch.setattr("nm_svc_artifacts.app.MAX_ARCHIVE_BYTES", 8)
    field = ("file", ("report.html", b"report"))
    assert client.post(_PAGES, files=[field, field]).status_code == 422
    assert (
        client.post(_PAGES, files=[field, ("name", (None, "no alias"))]).status_code
        == 422
    )
    assert (
        client.post(_PAGES, files={"file": ("large.zip", b"123456789")}).status_code
        == 413
    )
    assert (
        client.post(_PAGES, files={"file": ("other.txt", b"report")}).status_code == 422
    )
    assert (
        client.post(
            _PAGES,
            headers={"Content-Type": "multipart/form-data; boundary=cut"},
            content=(
                b'--cut\r\nContent-Disposition: form-data; name="file"; filename="report.html"\r\n\r\nx'
            ),
        ).status_code
        == 422
    )
    assert client.get(_PAGES).json() == []
    assert client.get(_FILES).json()["items"] == []
    assert list(root.iterdir()) == []


def test_publication_uses_request_guard_and_configured_origin(artifacts):
    client, _ = artifacts
    file = {"file": ("report.html", b"report")}
    assert (
        client.post(_PAGES, files=file, headers={"Origin": "null"}).status_code == 403
    )
    response = client.post(
        _PAGES,
        files=file,
        headers={
            "Host": "main.test",
            "Origin": "https://main.test",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert response.status_code == 201
    id = response.json()["id"]
    assert response.json()["url"] == f"{_ORIGIN}/p/{id}/"
    assert (
        client.put(f"{_PAGES}/{id}", files=file, headers={"Origin": "null"}).status_code
        == 403
    )
    assert (
        client.delete(
            f"{_PAGES}/{id}", headers={"Sec-Fetch-Site": "cross-site"}
        ).status_code
        == 403
    )
    assert client.get(f"{_PAGES}/{id}").json() == response.json()
    assert client.get("/artifacts/api/limits").json() == {
        "max_bytes": 32,
        "pages": {
            "max_archive_bytes": 100 * 1024**2,
            "max_snapshot_bytes": 250 * 1024**2,
            "max_asset_bytes": 100 * 1024**2,
            "max_files": 2000,
            "max_path_bytes": 512,
            "max_path_segments": 20,
        },
    }


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "",
        "https://pages.test",
        "https://pages.test:8443",
        "https://pages.test:010000",
        "http://pages.test:10000",
        "https://pages.test:10000/",
        "https://pages.test:10000/p",
        "https://pages.test:10000?",
        "https://pages.test:10000#",
        "https://user@pages.test:10000",
        "https://*.test:10000",
        "https://pages.test:10000\n",
        "https://-pages.test:10000",
    ],
)
def test_invalid_pages_origin_fails_startup(blob_root, monkeypatch, origin):
    if origin is None:
        monkeypatch.delenv("NM_PAGES_ORIGIN")
    else:
        monkeypatch.setenv("NM_PAGES_ORIGIN", origin)
    with pytest.raises(ValueError, match="NM_PAGES_ORIGIN"), TestClient(app):
        pytest.fail("invalid origin accepted")
    assert not blob_root.exists()


def test_disconnect_before_publication_commit_rolls_back(artifacts, monkeypatch):
    client, root = artifacts
    page = client.post(_PAGES, files={"file": ("old.html", b"old")}).json()
    id = page["id"]
    token = page_token(root, id)
    staged = Event()
    resume = Event()
    create_snapshot = PagePublisher._create_snapshot

    def pause_after_staging(*args):
        snapshot = create_snapshot(*args)
        staged.set()
        assert resume.wait(5)
        return snapshot

    monkeypatch.setattr(PagePublisher, "_create_snapshot", pause_after_staging)
    request = client.build_request(
        "PUT", f"{_PAGES}/{id}", files={"file": ("new.html", b"new")}
    )
    body = request.read()

    async def drive_request():
        received_body = False
        messages = []

        async def receive():
            nonlocal received_body
            if not received_body:
                received_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            assert await asyncio.to_thread(staged.wait, 5)
            asyncio.get_running_loop().call_soon(resume.set)
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        await asyncio.wait_for(
            app(
                {
                    "type": "http",
                    "method": "PUT",
                    "path": request.url.path,
                    "headers": [
                        (name.lower(), value) for name, value in request.headers.raw
                    ],
                    "query_string": b"",
                },
                receive,
                send,
            ),
            10,
        )
        return messages

    try:
        messages = client.portal.call(drive_request)
    finally:
        resume.set()
    assert messages[0]["status"] == 400, messages
    assert client.get(f"{_PAGES}/{id}").json() == page
    assert page_token(root, id) == token
    assert snapshot_bytes(root, token) == {"index.html": b"old"}
    assert [blob.read_bytes() for blob in root.glob("*/*")] == [b"old"]
    assert not list(root.glob(".upload-*"))


def test_page_reading_state(artifacts):
    client, _ = artifacts
    page = client.post(_PAGES, files={"file": ("a.html", b"a")}).json()
    other = client.post(_PAGES, files={"file": ("b.html", b"b")}).json()
    id, url = page["id"], f"{_PAGES}/{page['id']}"
    assert (page["last_opened_at"], page["done_at"]) == (None, None)

    opened = client.patch(url, json={"opened": True})
    assert opened.status_code == 200, opened.text
    assert opened.json()["last_opened_at"] and opened.json()["done_at"] is None
    done = client.patch(url, json={"done": True}).json()
    assert done["done_at"] and done["last_opened_at"] == opened.json()["last_opened_at"]
    # State never touches updated_at, which orders the library and keys the reader's frame.
    assert done["updated_at"] == page["updated_at"]
    assert [row["id"] for row in client.get(_PAGES).json()] == [other["id"], id]

    for body in (
        {},
        {"opened": True, "done": True},
        {"opened": False},
        {"opened": 1},
        {"done": "true"},
        {"done": 1},
        {"done": None},
        {"progress": {}},
        {"done": True, "x": 1},
    ):
        assert client.patch(url, json=body).status_code == 422, body
    assert client.patch(f"{_PAGES}/missing", json={"done": True}).status_code == 404
    assert (
        client.patch(url, json={"done": False}, headers={"Origin": "null"}).status_code
        == 403
    )
    assert client.get(url).json() == done

    # Replace keeps the state; done stays done.
    replaced = client.put(url, files={"file": ("a.html", b"a2")}).json()
    assert (replaced["last_opened_at"], replaced["done_at"]) == (
        done["last_opened_at"],
        done["done_at"],
    )
    undone = client.patch(url, json={"done": False}).json()
    assert undone["done_at"] is None and undone["last_opened_at"]

    # Delete removes the page with its state.
    assert client.delete(url).status_code == 204
    assert client.patch(url, json={"opened": True}).status_code == 404
    assert client.get(url).status_code == 404


def test_page_progress_is_validated_and_stored_compact(artifacts):
    client, root = artifacts
    page = client.post(_PAGES, files={"file": ("a.html", b"a")}).json()
    url = f"{_PAGES}/{page['id']}"
    assert page["progress"] is None

    def stored():
        with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
            return db.execute(
                "SELECT progress_json FROM pages WHERE id = ?", (page["id"],)
            ).fetchone()[0]

    progress = {"media": {"v": 12.5, "b_2-x": 3}, "section": "part-2"}
    saved = client.patch(url, json={"progress": progress})
    assert saved.status_code == 200, saved.text
    assert saved.json()["progress"] == {
        "media": {"b_2-x": 3.0, "v": 12.5},
        "section": "part-2",
    }
    # The server stores its own compact, sorted serialization, never the request bytes.
    assert stored() == '{"media":{"b_2-x":3.0,"v":12.5},"section":"part-2"}'
    # Progress never touches updated_at, which orders the library and keys the reader's frame.
    assert saved.json()["updated_at"] == page["updated_at"]

    ok_media = {"v": 1.0}
    long_id = "a" * 64
    for body in (
        {"progress": {"media": ok_media}},
        {"progress": {"section": None}},
        {"progress": {"media": ok_media, "section": None, "x": 1}},
        {"progress": {"media": {"v": {"t": 1}}, "section": None}},
        {"progress": {"media": {"v": [1]}, "section": None}},
        {"progress": {"media": [["v", 1]], "section": None}},
        {"progress": {"media": ok_media, "section": {"id": "a"}}},
        {"progress": {"media": {"v": True}, "section": None}},
        {"progress": {"media": {"v": "5"}, "section": None}},
        {"progress": {"media": {"v": -1}, "section": None}},
        {"progress": {"media": {"v": 86400.01}, "section": None}},
        {"progress": {"media": {"<b>": 1}, "section": None}},
        {"progress": {"media": {"a.b": 1}, "section": None}},
        {"progress": {"media": {"": 1}, "section": None}},
        {"progress": {"media": {long_id + "a": 1}, "section": None}},
        {"progress": {"media": {"v\n": 1}, "section": None}},
        {"progress": {"media": ok_media, "section": "<img src=x>"}},
        {"progress": {"media": ok_media, "section": ""}},
        {"progress": {"media": ok_media, "section": 5}},
        {"progress": {"media": ok_media, "section": True}},
        {
            "progress": {
                "media": {f"{i}{long_id[1:]}": 1 for i in range(9)},
                "section": None,
            }
        },
        {"progress": {"media": {f"v{i}": 1 for i in range(9)}, "section": None}},
        {"progress": {"media": ok_media, "section": "a" * 2000}},
        {"progress": None},
        {"progress": []},
        {"progress": "{}"},
        {"progress": {"media": ok_media, "section": None}, "done": True},
        {"progress": {"media": ok_media, "section": None}, "opened": True},
    ):
        assert client.patch(url, json=body).status_code == 422, body
    # Python's json reads NaN and Infinity; the model refuses them.
    for raw in ("NaN", "Infinity", "-Infinity"):
        body = '{"progress": {"media": {"v": RAW}, "section": null}}'.replace(
            "RAW", raw
        )
        response = client.patch(
            url, content=body, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 422, raw
    assert stored() == '{"media":{"b_2-x":3.0,"v":12.5},"section":"part-2"}'

    # At most 8 ids of 64 characters fit; the limits allow nothing over 1 KiB.
    full = {"media": {f"{i}{long_id[1:]}": 86400 for i in range(8)}, "section": long_id}
    assert client.patch(url, json={"progress": full}).status_code == 200
    assert len(stored().encode()) <= 1024
    assert client.patch(f"{_PAGES}/missing", json={"progress": full}).status_code == 404
    assert (
        client.patch(
            url, json={"progress": full}, headers={"Origin": "null"}
        ).status_code
        == 403
    )

    # Replace keeps the progress; delete removes it with the page.
    replaced = client.put(url, files={"file": ("a.html", b"a2")}).json()
    assert replaced["progress"] == client.get(url).json()["progress"]
    assert replaced["progress"]["section"] == long_id
    assert client.delete(url).status_code == 204
    with closing(sqlite3.connect(root.parent / "artifacts.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0


def test_folder_name_search_scoped_and_everywhere(artifacts):
    client, _ = artifacts
    # Active folders across multiple depths plus Unicode/LIKE-special names and trashed/excluded ones.
    root_reports = create_folder(client, "Reports")
    root_other = create_folder(client, "Scratch")
    root_special = create_folder(client, "100%_raw\\dir")
    root_unicode = create_folder(client, "Straße")
    child_reports = create_folder(client, "Q4-report", root_reports["id"])
    child_other = create_folder(client, "Notes", root_reports["id"])
    deep_reports = create_folder(client, "weekly_report", child_other["id"])
    excluded_reports = create_folder(client, "scratch-report", root_other["id"])
    trashed_reports = create_folder(client, "old-report", root_reports["id"])
    assert client.delete(f"{_FOLDERS}/{trashed_reports['id']}").status_code == 200

    root_file = upload(client, "root-report.txt", b"r")
    nested_resp = client.post(
        _FILES,
        params={"folder": root_reports["id"]},
        files={"file": ("sub-report.txt", b"s")},
    )
    assert nested_resp.status_code == 201
    nested_file = nested_resp.json()

    # Without q, the existing contract is unchanged: direct children locally, none everywhere.
    no_q_root = client.get(_FILES, params={"folder": ""}).json()
    assert [f["id"] for f in no_q_root["folders"]] == [
        root_special["id"],
        root_reports["id"],
        root_other["id"],
        root_unicode["id"],
    ]
    assert all("folder_path" not in f for f in no_q_root["folders"])
    no_q_everywhere = client.get(
        _FILES, params={"folder": "", "everywhere": "1"}
    ).json()
    assert no_q_everywhere["folders"] == []

    # Scoped search at root returns only matching direct-child folders (no folder_path) and matching root files.
    scoped_root = client.get(_FILES, params={"folder": "", "q": "REPORT"}).json()
    assert scoped_root["folders"] == [root_reports]
    assert "folder_path" not in scoped_root["folders"][0]
    assert scoped_root["items"] == [root_file]
    assert scoped_root["total"] == 1

    # Scoped search inside a folder returns only matching active direct children (no deleted or deep descendants).
    scoped_sub = client.get(
        _FILES, params={"folder": root_reports["id"], "q": "report"}
    ).json()
    assert scoped_sub["folders"] == [child_reports]
    assert "folder_path" not in scoped_sub["folders"][0]
    assert scoped_sub["items"] == [nested_file]
    assert scoped_sub["total"] == 1

    # Everywhere search returns matching active folders at any depth with folder_path attached.
    everywhere = client.get(
        _FILES, params={"folder": root_reports["id"], "everywhere": "1", "q": "report"}
    ).json()
    assert everywhere["folders"] == [
        {
            **child_reports,
            "folder_path": [{"id": root_reports["id"], "name": "Reports"}],
        },
        {**root_reports, "folder_path": []},
        {
            **excluded_reports,
            "folder_path": [{"id": root_other["id"], "name": "Scratch"}],
        },
        {
            **deep_reports,
            "folder_path": [
                {"id": root_reports["id"], "name": "Reports"},
                {"id": child_other["id"], "name": "Notes"},
            ],
        },
    ]
    assert len(everywhere["items"]) == 2
    assert everywhere["total"] == 2

    # Exclude drops excluded folder and its descendants from everywhere folder matches too.
    with_exclude = client.get(
        _FILES,
        params={
            "folder": "",
            "everywhere": "1",
            "q": "report",
            "exclude": root_other["id"],
        },
    ).json()
    assert [f["id"] for f in with_exclude["folders"]] == [
        child_reports["id"],
        root_reports["id"],
        deep_reports["id"],
    ]

    # Casefold (German ß -> ss) and LIKE wildcard escaping match file-search semantics exactly.
    assert [
        f["id"]
        for f in client.get(
            _FILES, params={"folder": "", "everywhere": "1", "q": "STRASSE"}
        ).json()["folders"]
    ] == [root_unicode["id"]]
    assert [
        f["id"]
        for f in client.get(_FILES, params={"folder": "", "q": "100%_raw\\"}).json()[
            "folders"
        ]
    ] == [root_special["id"]]
    assert (
        client.get(_FILES, params={"folder": "", "q": "100X_raw"}).json()["folders"]
        == []
    )

    # NUL byte in q matches neither files nor folders.
    nul = client.get(_FILES, params={"folder": "", "q": "rep\x00ort"}).json()
    assert nul["folders"] == []
    assert nul["items"] == []
    assert nul["total"] == 0

    # Publishable search keeps folders empty (page publisher picks HTML/ZIP files only).
    pub = client.get(
        _FILES, params={"everywhere": "1", "publishable": "1", "q": "report"}
    ).json()
    assert pub["folders"] == []


def test_folder_name_search_everywhere_response_size(artifacts):
    client, _ = artifacts
    # Measure global folder response size on a large multi-depth active hierarchy (200 matching folders).
    parents = [create_folder(client, f"alpha-group-{i:02d}") for i in range(20)]
    for i, parent in enumerate(parents):
        for j in range(9):
            create_folder(client, f"alpha-leaf-{i:02d}-{j:02d}", parent["id"])
    response = client.get(
        _FILES, params={"folder": "", "everywhere": "1", "q": "alpha"}
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["folders"]) == 200
    # 200 matching folders with paths should stay modest (< 64 KiB JSON).
    assert len(response.content) < 65_536, (
        f"response size {len(response.content)} bytes"
    )


def _listing_store(tmp_path, folders, files):
    """A Storage over raw folder and file rows, for listing work and order checks."""
    db = sqlite3.connect(tmp_path / "list.db", check_same_thread=False)
    store = storage.Storage(db, tmp_path / "blobs")
    with db:
        db.executemany(
            "INSERT INTO folders (id, parent_id, name, created_at, deleted_at) VALUES (?, ?, ?, '', ?)",
            folders,
        )
        db.executemany(
            "INSERT INTO files (id, name, mime, size, sha256, created_at, folder_id, deleted_at)"
            " VALUES (?, ?, 'text/plain', 1, '', '', ?, ?)",
            files,
        )
    return db, store


def _reference_listing(db, exclude, limit, offset):
    """The listing as one plain query: every active file outside exclude's tree, newest first."""
    where = """deleted_at IS NULL AND (folder_id IS NULL OR folder_id NOT IN (
        WITH RECURSIVE tree(id) AS (SELECT ? UNION ALL
        SELECT f.id FROM folders f JOIN tree ON f.parent_id = tree.id) SELECT id FROM tree))"""
    total = db.execute(f"SELECT count(*) FROM files WHERE {where}", (exclude,))
    rows = db.execute(
        f"SELECT id FROM files WHERE {where} ORDER BY rowid DESC LIMIT ? OFFSET ?",
        (exclude, limit, offset),
    )
    return [row[0] for row in rows], total.fetchone()[0]


def test_excluded_listing_work_follows_the_kept_side(tmp_path):
    # Live shape: synced scratch dwarfs real uploads, which are older than the sync.
    folders = [("scratch", None, "scratch", None)]
    folders += [(f"s{i}", "scratch", f"s{i}", None) for i in range(300)]
    folders += [(f"k{i}", None, f"k{i}", None) for i in range(5)]
    kept = [(f"u{i}", "u", f"k{i % 5}" if i % 3 else None, None) for i in range(300)]
    synced = [(f"x{i}", "x", f"s{i % 300}", None) for i in range(20_000)]
    db, store = _listing_store(tmp_path, folders, kept + synced)
    steps = 0

    def step():
        nonlocal steps
        steps += 1

    try:
        db.set_progress_handler(step, 1)
        for limit, offset in ((50, 0), (200, 0), (200, 100)):
            steps = 0
            rows = store.list("", limit, offset, None, False, "scratch", False, False)[
                0
            ]
            # Reading the kept side costs tens of VM steps per row; the synced side is never read.
            assert steps < 60 * (limit + offset + len(folders) // 50), steps
            db.set_progress_handler(None, 1)
            assert [row["id"] for row in rows] == _reference_listing(
                db, "scratch", limit, offset
            )[0]
            db.set_progress_handler(step, 1)
    finally:
        db.close()


def _tree(prefix, parent, width, depth, trashed=()):
    """Folder rows: width children per folder, depth levels below parent."""
    rows, level = [], [parent]
    for d in range(depth):
        below = []
        for above in level:
            for _ in range(width):
                fid = f"{prefix}{d}-{len(below)}"
                rows.append((fid, above, fid, "t" if fid in trashed else None))
                below.append(fid)
        level = below
    return rows


# name: (folder rows, excluded folder, whether the kept folders are merged)
_EXCLUDED_SHAPES = {
    "merge-scratch-root": (
        [("scratch", None, "scratch", None), *_tree("s", "scratch", 6, 2)]
        + [(f"k{i}", None, f"k{i}", None) for i in range(3)],
        "scratch",
        True,
    ),
    "merge-nested-with-trash": (
        [("top", None, "top", None), ("mid", "top", "mid", None)]
        + [("side", "top", "side", "t")]
        + _tree("s", "mid", 4, 2, trashed={"s1-3", "s0-2"}),
        "mid",
        True,
    ),
    "merge-small-subtree": (
        [*_tree("k", None, 4, 3), ("small", "k1-3", "small", None)]
        + [("small-child", "small", "small-child", None)],
        "small",
        True,
    ),
    "merge-even-split": (
        [("a", None, "a", None), ("a1", "a", "a1", None), ("b", None, "b", None)],
        "a",
        True,
    ),
    "scan-leaf": (
        [("leaf", None, "leaf", None), *_tree("k", None, 5, 2)],
        "leaf",
        False,
    ),
    # 17 + 289 kept folders pass MAX_MERGE_FOLDERS.
    "scan-over-cap": (
        [*_tree("k", None, 17, 2), ("small", "k0-5", "small", None)]
        + [("small-child", "small", "small-child", None)],
        "small",
        False,
    ),
}

# The last two pass SQLite's signed 64-bit OFFSET, which list clamps to.
_EXCLUDED_PAGES = (
    (1, 0),
    (7, 3),
    (50, 0),
    (200, 40),
    (5, 500),
    (5, 1 << 63),
    (5, 1 << 70),
)


@pytest.mark.parametrize("everywhere", [False, True])
@pytest.mark.parametrize("shape", sorted(_EXCLUDED_SHAPES))
def test_excluded_listing_matches_one_plain_query(tmp_path, shape, everywhere):
    folders, exclude, merges = _EXCLUDED_SHAPES[shape]
    ids = [row[0] for row in folders]
    # Trashing a folder trashes its files, as the store does.
    trashed = {row[0] for row in folders if row[3]}
    rng = random.Random(shape)
    files = []
    for n in range(300):
        parent = rng.choice([None, *ids])
        gone = parent in trashed or rng.random() < 0.15
        files.append((f"f{n}", "a", parent, "t" if gone else None))
    # everywhere lists every folder's files, whichever folder is open.
    folder = ids[-1] if everywhere else None
    db, store = _listing_store(tmp_path, folders, files)
    try:
        assert (store._folders_outside(exclude) is not None) == merges
        for limit, offset in _EXCLUDED_PAGES:
            want, total = _reference_listing(
                db, exclude, limit, min(offset, (1 << 63) - 1)
            )
            for include_total in (True, False):
                rows, got_total, _, _ = store.list(
                    "", limit, offset, folder, everywhere, exclude, False, include_total
                )
                assert [row["id"] for row in rows] == want, (limit, offset)
                assert got_total == (total if include_total else None)
    finally:
        db.close()


class _CountingDb:
    """The store's connection, counting the selector's folder rows and the merge's file cursors."""

    def __init__(self, db):
        self.db, self.folder_rows, self.file_cursors = db, 0, 0

    def __getattr__(self, name):
        return getattr(self.db, name)

    def execute(self, sql, params=()):
        cursor = self.db.execute(sql, params)
        if "INDEXED BY files_folder_id" in sql:
            self.file_cursors += 1
        # The selector's child reads; other folder queries (breadcrumbs, folder lists) are not its cost.
        if not sql.startswith("SELECT id FROM folders"):
            return cursor
        counter = self

        class Rows:
            def __iter__(self):
                for row in cursor:
                    counter.folder_rows += 1
                    yield row

            def fetchone(self):
                row = cursor.fetchone()
                counter.folder_rows += row is not None
                return row

            def close(self):
                cursor.close()

        return Rows()


def test_excluded_listing_selector_reads_a_bounded_number_of_folders(tmp_path):
    # Nearly even: 600 kept folders beside a 600-folder excluded tree, every file kept.
    folders = [(f"k{i}", None, f"k{i}", None) for i in range(600)]
    folders += [("scratch", None, "scratch", None)]
    folders += [(f"s{i}", "scratch", f"s{i}", None) for i in range(599)]
    files = [(f"f{i}", "a", f"k{i % 600}", None) for i in range(1200)]
    db, store = _listing_store(tmp_path, folders, files)
    counting = _CountingDb(db)
    cap = 256  # storage.MAX_MERGE_FOLDERS, read after the behavior checks
    try:
        store.db = counting
        rows = store.list("", 50, 0, None, False, "scratch", False, False)[0]
        store.db = db
        # Over the cap: the walk stops after MAX_MERGE_FOLDERS + 1 rows and the scan runs.
        assert counting.folder_rows <= cap + 1, counting.folder_rows
        assert counting.file_cursors == 0
        assert [row["id"] for row in rows] == _reference_listing(db, "scratch", 50, 0)[
            0
        ]
    finally:
        db.close()


def test_excluded_listing_over_the_cap_costs_about_the_scan(tmp_path):
    # Wide root with a small nested exclusion, with ANALYZE stats.
    folders = [(f"k{i}", None, f"k{i}", None) for i in range(3000)]
    folders += [("small", "k7", "small", None), ("small-child", "small", "c", None)]
    files = [(f"f{i}", "a", f"k{i % 3000}", None) for i in range(6000)]
    files += [(f"x{i}", "a", "small-child", None) for i in range(200)]
    db, store = _listing_store(tmp_path, folders, files)
    db.execute("ANALYZE")
    cap = 256  # storage.MAX_MERGE_FOLDERS, read after the behavior checks
    steps = 0

    def step():
        nonlocal steps
        steps += 1

    def measure():
        nonlocal steps
        steps = 0
        db.set_progress_handler(step, 1)
        try:
            return store.list("", 50, 0, None, False, "small", False, True)[:2], steps
        finally:
            db.set_progress_handler(None, 1)

    try:
        head, head_steps = measure()
        store._folders_outside = lambda exclude: None
        base, base_steps = measure()
        assert head == base
        # The walk is one indexed root read of MAX_MERGE_FOLDERS rows plus the leaf check.
        assert head_steps < base_steps + 10 * (cap + 1), (
            head_steps,
            base_steps,
        )
        assert storage.MAX_MERGE_FOLDERS == cap
    finally:
        db.close()
