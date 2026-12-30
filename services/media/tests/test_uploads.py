"""NM-309 browser upload: outside input, chunk framing, byte writes, and one body.

Real filesystem in a temp dir, real SQLite, deterministic barriers (no sleeps).
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_upload_env import (
    HANG_GUARD,
    RESERVE,
    Env,
    drain,
    join_or_fail,
    make_app,
    make_env,
)
from nm_svc_media import storage, upload_api, uploads
from nm_svc_media.uploads import METADATA_ALLOWANCE_BYTES

API = "/media/api"
TESTS = Path(__file__).resolve().parent


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


@pytest.fixture
def locks() -> tuple[threading.Lock, threading.Lock]:
    """(owner, body)."""
    return threading.Lock(), threading.Lock()


def _app(env: Env, locks):
    return make_app(env, *locks)


@pytest.fixture
def client(env: Env, locks):
    with TestClient(_app(env, locks)) as c:
        yield c


def _create(client, name="Clip (2020).mkv", size=10, client_id=None):
    cid = client_id or str(uuid.uuid4())
    return client.post(
        f"{API}/uploads", json={"client_id": cid, "name": name, "size": size}
    )


def _patch(client, uid, offset, data: bytes, **headers):
    h = {
        "content-type": "application/octet-stream",
        "upload-offset": str(offset),
        "upload-length": str(len(data)),
    }
    h.update(headers)
    return client.patch(f"{API}/uploads/{uid}", content=data, headers=h)


def _row(env: Env, uid: str):
    with storage._tx(env.db) as db:
        return uploads._load(db, uid)


def _candidates(env: Env):
    with storage._tx(env.db) as db:
        return db.execute("SELECT id, state, source_relpath FROM candidates").fetchall()


# --- create validation ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "status"),
    [
        ("../x.mkv", 422),
        ("a/b.mkv", 422),
        (".hidden.mkv", 422),
        (" lead.mkv", 422),
        ("zero\u200bwidth.mkv", 422),
        ("Cafe\u0301.mkv", 422),  # not NFC
        ("x" * 252 + ".mkv", 422),
        ("film.srt", 415),
        ("notes.txt", 415),
        (7, 422),
    ],
)
def test_create_rejects_unsafe_or_non_video_names(client, env, name, status):
    r = _create(client, name=name)
    assert r.status_code == status, r.text
    assert not env.private.exists() or os.listdir(env.private) == []


def test_lone_surrogate_name_gets_the_fixed_invalid_name_reply(client, env):
    cid = uuid.uuid4()
    body = f'{{"client_id": "{cid}", "name": "a\\ud800.mkv", "size": 3}}'
    r = client.post(
        f"{API}/uploads", content=body, headers={"content-type": "application/json"}
    )
    assert r.status_code == 422 and r.json()["code"] == "invalid_name", r.text


@pytest.mark.parametrize("size", [0, -1, 1.5, "10", True, 1 << 51])
def test_create_rejects_bad_sizes(client, size):
    r = _create(client, size=size)
    assert r.status_code == 422


def test_create_body_is_bounded_and_strict(client):
    big = {"client_id": str(uuid.uuid4()), "name": "a.mkv", "size": 1, "x": "y" * 5000}
    assert (
        client.post(
            f"{API}/uploads",
            content=json.dumps(big),
            headers={"content-type": "application/json"},
        ).status_code
        == 413
    )
    extra = {"client_id": str(uuid.uuid4()), "name": "a.mkv", "size": 1, "x": 1}
    assert client.post(f"{API}/uploads", json=extra).status_code == 400
    assert (
        client.post(
            f"{API}/uploads", content=b"{", headers={"content-type": "application/json"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"{API}/uploads", content=b"{}", headers={"content-type": "text/plain"}
        ).status_code
        == 415
    )
    bad_id = {"client_id": "not-a-uuid", "name": "a.mkv", "size": 1}
    assert client.post(f"{API}/uploads", json=bad_id).status_code == 400
    deep = client.post(
        f"{API}/uploads",
        content=b"[" * 2000 + b"]" * 2000,
        headers={"content-type": "application/json"},
    )
    assert deep.status_code == 400 and deep.json()["code"] == "invalid_json"


def test_create_is_idempotent_per_tab_uuid_and_journals_private_slot(client, env):
    cid = str(uuid.uuid4())
    first = _create(client, client_id=cid)
    assert first.status_code == 201
    again = _create(client, client_id=cid)
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
    assert _create(client, client_id=cid, size=11).status_code == 409
    body = first.json()
    assert body["state"] == "receiving" and body["offset"] == 0 and body["size"] == 10
    st = os.stat(env.private)
    assert oct(st.st_mode & 0o777) == "0o700"
    (slot,) = os.listdir(env.private)
    sst = os.lstat(env.private / slot)
    assert sst.st_size == 0 and sst.st_mode & 0o777 == 0o600 and sst.st_nlink == 1
    assert _row(env, body["id"]).file_ino == sst.st_ino


def test_reserve_admission_boundary(client, env):
    size = 100
    env.free[0] = RESERVE + size + METADATA_ALLOWANCE_BYTES - 1
    r = _create(client, size=size)
    assert r.status_code == 507 and r.json()["code"] == "space_reserve"
    env.free[0] += 1
    assert _create(client, size=size).status_code == 201


# --- chunk framing: refusals read nothing -------------------------------------------


def _spy(app):
    received: list[str] = []

    async def wrapped(scope, receive, send):
        async def spy_receive():
            msg = await receive()
            if (
                scope.get("method") == "PATCH"
                and msg["type"] == "http.request"
                and msg.get("body")
            ):
                received.append(scope["path"])
            return msg

        await app(scope, spy_receive, send)

    return wrapped, received


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ({"upload-length": None}, 411, "length_required"),
        ({"content-type": "text/plain"}, 415, "unsupported_media_type"),
        ({"content-encoding": "gzip"}, 415, "unsupported_encoding"),
        ({"upload-offset": "03"}, 400, "invalid_header"),
        ({"upload-offset": "1"}, 409, "offset_mismatch"),
        ({"upload-length": "9000000"}, 413, "chunk_too_large"),
        ({"origin": "https://elsewhere.example"}, 403, None),
    ],
)
def test_patch_refusals_read_no_body_and_change_nothing(
    env, locks, headers, status, code
):
    app, received = _spy(_app(env, locks))
    with TestClient(app) as c:
        uid = _create(c, size=4).json()["id"]
        h = {
            "content-type": "application/octet-stream",
            "upload-offset": "0",
            "upload-length": "4",
        }
        for k, v in headers.items():
            if v is None:
                h.pop(k)
            else:
                h[k] = v
        r = c.patch(f"{API}/uploads/{uid}", content=b"abcd", headers=h)
        assert r.status_code == status, r.text
        if code:
            assert r.json()["code"] == code
        if code == "offset_mismatch":
            assert r.json()["offset"] == 0
    assert received == []
    assert _row(env, uid).committed == 0
    assert os.path.getsize(env.private / f".{uid}.nmpart") == 0


def test_patch_refusals_for_busy_mount_and_reserve_read_nothing(env, locks):
    app, received = _spy(_app(env, locks))
    with TestClient(app) as c:
        uid = _create(c, size=4).json()["id"]
        assert locks[1].acquire(blocking=False)
        try:
            r = _patch(c, uid, 0, b"abcd")
            # Another body is being received: retry later, nothing read.
            assert r.status_code == 409 and r.headers["retry-after"] == "1"
            assert r.json()["code"] == "upload_busy"
        finally:
            locks[1].release()
        env.free[0] = RESERVE
        assert _patch(c, uid, 0, b"abcd").status_code == 507
        env.free[0] = 10**12
        env.free[0] = None  # unknown free space fails closed
        assert _patch(c, uid, 0, b"abcd").status_code == 503
    assert received == []


def test_short_and_excess_bodies_never_commit(client, env):
    uid = _create(client, size=10).json()["id"]
    short = _patch(client, uid, 0, b"abcd", **{"upload-length": "5"})
    assert short.status_code == 400
    excess = _patch(client, uid, 0, b"abcdef", **{"upload-length": "5"})
    assert excess.status_code == 400
    assert _row(env, uid).committed == 0
    assert os.path.getsize(env.private / f".{uid}.nmpart") == 0


def test_chunk_without_http_length_but_with_app_length_commits(client, env):
    uid = _create(client, size=6).json()["id"]

    def gen():
        yield b"abc"
        yield b"def"

    r = client.patch(
        f"{API}/uploads/{uid}",
        content=gen(),
        headers={
            "content-type": "application/octet-stream",
            "upload-offset": "0",
            "upload-length": "6",
        },
    )
    assert r.status_code == 200 and r.json()["offset"] == 6
    assert (env.private / f".{uid}.nmpart").read_bytes() == b"abcdef"


# --- complete ----------------------------------------------------------------------


def test_incomplete_complete_reports_offset(client):
    uid = _create(client, size=4).json()["id"]
    assert _patch(client, uid, 0, b"ab").status_code == 200
    r = client.post(f"{API}/uploads/{uid}/complete")
    assert r.status_code == 409 and r.json() == {
        "code": "incomplete_upload",
        "detail": "The file is not fully sent yet.",
        "offset": 2,
    }


# --- recovery ----------------------------------------------------------------------


def test_restart_truncates_uncommitted_tail_before_new_bytes(client, env, locks):
    uid = _create(client, size=6).json()["id"]
    _patch(client, uid, 0, b"abc")
    with open(env.private / f".{uid}.nmpart", "ab") as f:
        f.write(b"ZZ")  # acknowledged prefix + unacknowledged tail
    assert _patch(client, uid, 3, b"def").status_code == 200
    assert (env.private / f".{uid}.nmpart").read_bytes() == b"abcdef"


def test_short_or_substituted_partial_is_an_integrity_error(client, env):
    uid = _create(client, size=6).json()["id"]
    _patch(client, uid, 0, b"abc")
    slot = env.private / f".{uid}.nmpart"
    os.truncate(slot, 1)
    r = _patch(client, uid, 3, b"def")
    assert r.status_code == 409 and r.json()["code"] == "upload_integrity"
    # Keep the old inode alive so the substitute cannot reuse its number (ext4 does).
    slot.rename(env.private / "displaced")
    slot.write_bytes(b"abc")
    os.chmod(slot, 0o600)
    assert _patch(client, uid, 3, b"def").json()["code"] == "upload_integrity"
    assert slot.read_bytes() == b"abc"


class _Recording:
    """A connection that remembers whether a chunk commit's offset CAS ran in it."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self.offset_cas = False

    def execute(self, sql: str, *args):
        self.offset_cas |= sql.startswith("UPDATE web_uploads SET committed")
        return self._db.execute(sql, *args)

    def __getattr__(self, name: str):
        return getattr(self._db, name)


@contextmanager
def _failing_commit(env: Env, *, after_commit: bool):
    """Only the chunk commit's write transaction fails (before or after it commits)."""
    real = storage._tx

    @contextmanager
    def tx(database=None, *, write=False):
        with real(database, write=write) as db:
            rec = _Recording(db)
            yield rec
            if rec.offset_cas and not after_commit:
                raise sqlite3.OperationalError("disk I/O error")
        if rec.offset_cas and after_commit:
            raise sqlite3.OperationalError("disk I/O error")

    storage._tx = tx
    try:
        yield
    finally:
        storage._tx = real


def test_uncertain_commit_resolved_from_fresh_read(client, env):
    uid = _create(client, size=6).json()["id"]
    with _failing_commit(env, after_commit=True):
        r = _patch(client, uid, 0, b"abc")
    assert r.status_code == 200 and r.json()["offset"] == 3
    with _failing_commit(env, after_commit=False):
        r = _patch(client, uid, 3, b"def")
    assert r.status_code == 503
    assert _row(env, uid).committed == 3
    assert (env.private / f".{uid}.nmpart").read_bytes() == b"abc"


# --- concurrency -------------------------------------------------------------------


def _scope(method: str, path: str, headers) -> dict:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
        "scheme": "http",
        "http_version": "1.1",
        "root_path": "",
        "asgi": {"version": "3.0"},
    }


def _chunk_headers(offset: int, length: int):
    return [
        ("content-type", "application/octet-stream"),
        ("upload-offset", str(offset)),
        ("upload-length", str(length)),
    ]


async def _asgi(app, method, path, headers=(), parts=(b"",), *, hold=None, held=None):
    """One ASGI request; with `hold`, `held` is set when the body waits before its last part."""
    parts = list(parts)
    out: list[dict] = []

    async def receive():
        if hold is not None and len(parts) == 1:
            held.set()
            await hold.wait()
        if parts:
            p = parts.pop(0)
            return {"type": "http.request", "body": p, "more_body": bool(parts)}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        out.append(msg)

    await app(_scope(method, path, headers), receive, send)
    return out[0]["status"]


async def _until(event: asyncio.Event, task: asyncio.Task) -> None:
    """Wait for `event`, surfacing the request's own outcome if it ends first."""
    waiter = asyncio.ensure_future(event.wait())
    try:
        done, _ = await asyncio.wait(
            {waiter, task}, timeout=HANG_GUARD, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        waiter.cancel()
    if waiter not in done:
        if task in done:
            pytest.fail(f"request ended before the barrier: {task.result()!r}")
        pytest.fail("barrier not reached")


def test_one_active_body_and_reads_stay_responsive(env, locks):
    app = _app(env, locks)
    with TestClient(app) as c:
        uid = _create(c, size=8).json()["id"]
    path = f"{API}/uploads/{uid}"

    async def run():
        gate = asyncio.Event()
        in_body = asyncio.Event()
        first = asyncio.create_task(
            _asgi(
                app,
                "PATCH",
                path,
                _chunk_headers(0, 8),
                [b"abcd", b"efgh"],
                hold=gate,
                held=in_body,
            )
        )
        try:
            await _until(in_body, first)
            assert locks[1].locked()
            assert (
                await asyncio.wait_for(_asgi(app, "GET", f"{API}/library"), HANG_GUARD)
                == 200
            )
            assert (
                await asyncio.wait_for(_asgi(app, "GET", "/media/healthz"), HANG_GUARD)
                == 200
            )
            second = _asgi(app, "PATCH", path, _chunk_headers(0, 8), [b"abcdefgh"])
            assert await asyncio.wait_for(second, HANG_GUARD) == 409
            gate.set()
            assert await asyncio.wait_for(asyncio.shield(first), HANG_GUARD) == 200
        finally:
            gate.set()
            await drain(first)

    asyncio.run(run())
    assert _row(env, uid).committed == 8


def test_disconnect_mid_body_settles_and_releases_owner(env, locks):
    app = _app(env, locks)
    with TestClient(app) as c:
        uid = _create(c, size=8).json()["id"]

    async def run():
        msgs = [
            {"type": "http.request", "body": b"abcd", "more_body": True},
            {"type": "http.disconnect"},
        ]

        async def receive():
            return msgs.pop(0)

        async def send(_m):
            pass

        await asyncio.wait_for(
            app(
                _scope("PATCH", f"{API}/uploads/{uid}", _chunk_headers(0, 8)),
                receive,
                send,
            ),
            HANG_GUARD,
        )

    asyncio.run(run())
    assert not locks[1].locked()
    assert _row(env, uid).committed == 0
    assert os.path.getsize(env.private / f".{uid}.nmpart") == 0


def _blocking_step(monkeypatch, name: str):
    """Hold `ChunkWriter.<name>` in its worker thread until `go` is set."""
    entered, go = threading.Event(), threading.Event()
    real = getattr(uploads.ChunkWriter, name)

    def step(self, *args, **kwargs):
        entered.set()
        assert go.wait(HANG_GUARD)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(uploads.ChunkWriter, name, step)
    return entered, go


def _cancel_route_while(app, path, entered: threading.Event, go: threading.Event):
    async def run():
        route = asyncio.create_task(
            _asgi(app, "PATCH", path, _chunk_headers(0, 8), [b"abcdefgh"])
        )
        try:
            assert await asyncio.wait_for(
                asyncio.to_thread(entered.wait, HANG_GUARD), HANG_GUARD + 1
            )
            owners = list(upload_api._OWNERS)
            assert len(owners) == 1
            route.cancel()
            await join_or_fail(route, go.set, "canceled route")
            # The owner keeps the upload until its in-flight step returns.
            assert not owners[0].done()
            go.set()
            await asyncio.wait_for(
                asyncio.gather(*owners, return_exceptions=True), HANG_GUARD
            )
        finally:
            go.set()
            await drain(route)

    asyncio.run(run())


def test_route_cancel_during_write_stops_receiving_and_drops_the_tail(
    env, locks, monkeypatch
):
    app = _app(env, locks)
    with TestClient(app) as c:
        uid = _create(c, size=12).json()["id"]
    entered, go = _blocking_step(monkeypatch, "write")
    _cancel_route_while(app, f"{API}/uploads/{uid}", entered, go)
    assert not locks[1].locked()
    assert _row(env, uid).committed == 0
    assert os.path.getsize(env.private / f".{uid}.nmpart") == 0
    monkeypatch.undo()
    with TestClient(app) as c:
        assert _patch(c, uid, 0, b"abcdefgh").json()["offset"] == 8


@pytest.mark.parametrize(
    "outcome", ["committed", "unknown_committed", "unknown_rolled_back"]
)
def test_route_cancel_during_commit_keeps_the_durable_offset(
    env, locks, monkeypatch, outcome
):
    app = _app(env, locks)
    with TestClient(app) as c:
        uid = _create(c, size=12).json()["id"]
    entered, go = _blocking_step(monkeypatch, "commit")
    if outcome != "committed":
        # The commit reports an error and the fresh read cannot settle it.
        monkeypatch.setattr(uploads.ChunkWriter, "_reread", lambda self: None)
        failing = _failing_commit(env, after_commit=outcome == "unknown_committed")
    else:
        failing = nullcontext()
    with failing:
        _cancel_route_while(app, f"{API}/uploads/{uid}", entered, go)
    assert not locks[1].locked()
    durable = _row(env, uid).committed
    assert durable == (0 if outcome == "unknown_rolled_back" else 8)
    # Unknown outcomes keep the tail; the durable offset alone decides what stays.
    assert os.path.getsize(env.private / f".{uid}.nmpart") == 8
    monkeypatch.undo()
    with TestClient(app) as c:
        rest = b"abcdefghijkl"[durable:]
        assert _patch(c, uid, durable, rest).json()["offset"] == 12
    assert (env.private / f".{uid}.nmpart").read_bytes() == b"abcdefghijkl"
