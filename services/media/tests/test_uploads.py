"""NM-309 browser upload: outside input, byte writes, recovery, handoff, and holds.

Real filesystem in a temp dir, real SQLite, deterministic barriers (no sleeps).
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_upload_env import RESERVE, Env, make_env
from nm_svc_media import storage, upload_api, uploads
from nm_svc_media.app import create_app
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinProbeResult,
    JellyfinSearchResult,
)
from nm_svc_media.mount import MountCheckResult
from nm_svc_media.reconciler import reconcile_once
from nm_svc_media.uploads import METADATA_ALLOWANCE_BYTES, UploadAuthority

API = "/media/api"
TESTS = Path(__file__).resolve().parent


class _NoJellyfin(JellyfinClient):
    def search_movies(self, config, *, title, year):
        return JellyfinSearchResult(ok=True, items=())


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


@pytest.fixture
def locks() -> tuple[threading.Lock, threading.Lock]:
    return threading.Lock(), threading.Lock()


def _app(env: Env, locks):
    reconcile_lock, owner = locks
    return create_app(
        config_loader=lambda: env.cfg,
        mount_checker=lambda _c: MountCheckResult(ok=True, layout_verified=True),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable"),
        database=env.db,
        enable_scheduler=False,
        mount_guard_factory=env.guard,
        reconcile_lock=reconcile_lock,
        upload_owner=owner,
    )


@pytest.fixture
def client(env: Env, locks):
    with TestClient(_app(env, locks)) as c:
        yield c


def _reconcile(env: Env, locks, now: datetime | None = None):
    reconcile_lock, owner = locks
    return reconcile_once(
        config_loader=lambda: env.cfg,
        mount_guard_factory=env.guard,
        jellyfin_client=_NoJellyfin(),
        database=env.db,
        now_fn=(lambda: now) if now else None,
        execute_plans=False,
        deliver_outboxes=False,
        lock=reconcile_lock,
        upload_owner=owner,
    )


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
    return uploads.read_upload(uid, database=env.db)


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
    assert _row(env, body["id"]).stage_ino == sst.st_ino


def test_one_admitted_session_is_kept_until_its_durable_idle_expiry(env, locks):
    clock = [datetime(2026, 6, 1, tzinfo=UTC)]
    u = UploadAuthority(
        config_loader=lambda: env.cfg,
        mount_guard_factory=env.guard,
        database=env.db,
        owner=locks[1],
        reconcile=locks[0],
        now_fn=lambda: clock[0],
    )
    first, _ = u.mutate("create", str(uuid.uuid4()), name="a.mkv", size=5)
    # A second tab during a long network pause of the first: busy, never a supersede.
    for later in (timedelta(minutes=11), uploads.IDLE_EXPIRY - timedelta(seconds=1)):
        clock[0] = datetime(2026, 6, 1, tzinfo=UTC) + later
        with pytest.raises(uploads.UploadError) as exc:
            u.mutate("create", str(uuid.uuid4()), name="b.mkv", size=5)
        assert exc.value.code == "upload_busy"
        assert _row(env, first.id).phase == "receiving"
    clock[0] = datetime(2026, 6, 1, tzinfo=UTC) + uploads.IDLE_EXPIRY
    # Only the reconcile pass carries out the expiry; admission then succeeds.
    with locks[0]:
        u.reconcile_pass()
    second, created = u.mutate("create", str(uuid.uuid4()), name="b.mkv", size=5)
    assert created and _row(env, first.id) is None
    assert os.listdir(env.private) == [f"{second.id}.part"]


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
    assert os.path.getsize(env.private / f"{uid}.part") == 0


def test_patch_refusals_for_busy_mount_and_reserve_read_nothing(env, locks):
    app, received = _spy(_app(env, locks))
    with TestClient(app) as c:
        uid = _create(c, size=4).json()["id"]
        assert locks[1].acquire(blocking=False)
        try:
            r = _patch(c, uid, 0, b"abcd")
            assert r.status_code == 409 and r.headers["retry-after"] == "1"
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
    assert os.path.getsize(env.private / f"{uid}.part") == 0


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
    assert (env.private / f"{uid}.part").read_bytes() == b"abcdef"


# --- full flow and handoff -------------------------------------------------------------


def test_full_upload_hands_off_one_observing_candidate(client, env, locks):
    data = os.urandom(3 * 1024 * 1024 + 7)
    uid = _create(client, size=len(data)).json()["id"]
    pos = 0
    for step in (2 * 1024 * 1024, len(data) - 2 * 1024 * 1024):
        r = _patch(client, uid, pos, data[pos : pos + step])
        assert r.status_code == 200, r.text
        pos += step
        assert r.json()["offset"] == pos
    early = client.post(f"{API}/uploads/{uid}/complete")
    assert early.status_code == 200 and early.json()["state"] == "complete"
    cand_id = early.json()["candidate_id"]
    again = client.post(f"{API}/uploads/{uid}/complete").json()
    assert again["candidate_id"] == cand_id and again["size"] is None
    assert (env.incoming / "Clip (2020).mkv").read_bytes() == data
    assert os.listdir(env.private) == []
    rows = _candidates(env)
    assert [(r["id"], r["state"], r["source_relpath"]) for r in rows] == [
        (cand_id, "observing", "incoming/Clip (2020).mkv")
    ]
    _reconcile(env, locks)
    assert len(_candidates(env)) == 1
    assert client.delete(f"{API}/uploads/{uid}").json()["code"] == "already_complete"


def test_incomplete_complete_reports_offset(client):
    uid = _create(client, size=4).json()["id"]
    assert _patch(client, uid, 0, b"ab").status_code == 200
    r = client.post(f"{API}/uploads/{uid}/complete")
    assert r.status_code == 409 and r.json() == {
        "code": "incomplete_upload",
        "detail": "The file is not fully sent yet.",
        "offset": 2,
    }


def test_handoff_waits_for_reconcile_lock_then_next_pass_settles(client, env, locks):
    uid = _create(client, size=3).json()["id"]
    _patch(client, uid, 0, b"xyz")
    assert locks[0].acquire(blocking=False)
    try:
        r = client.post(f"{API}/uploads/{uid}/complete").json()
        assert r["state"] == "finalizing"
        assert not (env.incoming / "Clip (2020).mkv").exists()
    finally:
        locks[0].release()
    _reconcile(env, locks)
    assert _row(env, uid).phase == "complete"
    assert len(_candidates(env)) == 1


def test_name_conflict_including_case_alias_keeps_stage_and_allows_abort(client, env):
    (env.incoming / "CLIP (2020).MKV").write_bytes(b"foreign")
    uid = _create(client, size=3).json()["id"]
    _patch(client, uid, 0, b"xyz")
    r = client.post(f"{API}/uploads/{uid}/complete").json()
    assert r["state"] == "finalizing" and r["issue"] == "name_conflict"
    assert (env.incoming / "CLIP (2020).MKV").read_bytes() == b"foreign"
    assert client.delete(f"{API}/uploads/{uid}").status_code == 204
    assert os.listdir(env.private) == []
    assert client.get(f"{API}/uploads/{uid}").status_code == 404


def test_handoff_floor_check_blocks_rename_below_reserve(client, env, locks):
    uid = _create(client, size=3).json()["id"]
    _patch(client, uid, 0, b"xyz")
    env.free[0] = RESERVE
    r = client.post(f"{API}/uploads/{uid}/complete").json()
    assert r["state"] == "finalizing" and r["issue"] == "space_reserve"
    assert not (env.incoming / "Clip (2020).mkv").exists()
    env.free[0] = 10**12
    _reconcile(env, locks)
    assert _row(env, uid).phase == "complete"


def test_abort_removes_only_own_slot_and_expiry_cleans_idle(client, env, locks):
    uid = _create(client, size=3).json()["id"]
    assert client.delete(f"{API}/uploads/{uid}").status_code == 204
    assert client.delete(f"{API}/uploads/{uid}").status_code == 204
    assert os.listdir(env.private) == []
    uid2 = _create(client, size=3).json()["id"]
    _patch(client, uid2, 0, b"x", **{"upload-length": "1"})
    later = datetime.now(UTC) + uploads.IDLE_EXPIRY + timedelta(minutes=1)
    _reconcile(env, locks, now=later)
    assert _row(env, uid2) is None and os.listdir(env.private) == []


# --- recovery ----------------------------------------------------------------------


def test_restart_truncates_uncommitted_tail_before_new_bytes(client, env, locks):
    uid = _create(client, size=6).json()["id"]
    _patch(client, uid, 0, b"abc")
    with open(env.private / f"{uid}.part", "ab") as f:
        f.write(b"ZZ")  # acknowledged prefix + unacknowledged tail
    _reconcile(env, locks)
    assert (env.private / f"{uid}.part").read_bytes() == b"abc"
    assert _patch(client, uid, 3, b"def").status_code == 200
    assert (env.private / f"{uid}.part").read_bytes() == b"abcdef"


def test_short_or_substituted_partial_is_an_integrity_error(client, env):
    uid = _create(client, size=6).json()["id"]
    _patch(client, uid, 0, b"abc")
    slot = env.private / f"{uid}.part"
    os.truncate(slot, 1)
    r = _patch(client, uid, 3, b"def")
    assert r.status_code == 409 and r.json()["code"] == "upload_integrity"
    # Keep the old inode alive so the substitute cannot reuse its number (ext4 does).
    slot.rename(env.private / "displaced")
    slot.write_bytes(b"abc")
    os.chmod(slot, 0o600)
    assert _patch(client, uid, 3, b"def").json()["code"] == "upload_integrity"
    assert slot.read_bytes() == b"abc"


@contextmanager
def _failing_commit(env: Env, *, after_commit: bool):
    real = storage._tx

    @contextmanager
    def tx(database=None, *, write=False):
        with real(database, write=write) as db:
            yield db
            if write and not after_commit:
                raise sqlite3.OperationalError("disk I/O error")
        if write and after_commit:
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
    assert (env.private / f"{uid}.part").read_bytes() == b"abc"


def _kill_script(env: Env, body: str) -> str:
    return f"""
import os, sys, threading
sys.path.insert(0, {str(TESTS)!r})
from pathlib import Path
from media_upload_env import make_env
from nm_svc_media import uploads
env = make_env(Path({str(env.tmp)!r}), init=False)
u = uploads.UploadAuthority(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
                    database=env.db, owner=threading.Lock(), reconcile=threading.Lock())
{body}
"""


def _run_killed(env: Env, body: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", _kill_script(env, body)],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 9, proc.stderr.decode()


def test_process_kill_between_create_intent_and_exclusive_create(env, locks):
    cid = str(uuid.uuid4())
    _run_killed(
        env,
        f"""
uploads.UploadAuthority._create_slot = lambda self, place, row: os._exit(9)
u.mutate("create", {cid!r}, name="a.mkv", size=4)
""",
    )
    (row,) = [r for r in _all_rows(env)]
    assert row.phase == "creating" and os.listdir(env.private) == []
    _reconcile(env, locks)
    row = _row(env, row.id)
    assert row.phase == "receiving" and os.listdir(env.private) == [row.slot]


def _all_rows(env: Env):
    with storage._tx(env.db) as db:
        return [uploads._row(r) for r in db.execute("SELECT * FROM web_uploads")]


def test_process_kill_after_write_before_offset_commit(client, env, locks):
    uid = _create(client, size=6).json()["id"]
    _run_killed(
        env,
        f"""
w = u.mutate("chunk", {uid!r}, offset=0, length=6)
w.write(b"abcdef")
os.fsync(w._fd)
os._exit(9)
""",
    )
    assert (env.private / f"{uid}.part").read_bytes() == b"abcdef"
    assert _row(env, uid).committed == 0
    _reconcile(env, locks)
    assert (env.private / f"{uid}.part").read_bytes() == b""
    assert _patch(client, uid, 0, b"abcdef").json()["offset"] == 6


def test_process_kill_after_rename_before_registration(client, env, locks):
    uid = _create(client, size=3).json()["id"]
    _patch(client, uid, 0, b"xyz")
    _run_killed(
        env,
        f"""
uploads.UploadAuthority._register = lambda self, row, mount: os._exit(9)
u.complete({uid!r})
""",
    )
    assert (env.incoming / "Clip (2020).mkv").read_bytes() == b"xyz"
    assert _row(env, uid).phase == "finalizing" and _candidates(env) == []
    # A stable window passes: the held inode is never discovered as a fresh drop.
    _reconcile(env, locks)
    assert _row(env, uid).phase == "complete"
    rows = _candidates(env)
    assert len(rows) == 1 and rows[0]["id"] == _row(env, uid).candidate_id


def test_unprovable_finalizing_location_publishes_nothing(client, env, locks):
    uid = _create(client, size=3).json()["id"]
    _patch(client, uid, 0, b"xyz")
    assert locks[0].acquire(blocking=False)
    try:
        client.post(f"{API}/uploads/{uid}/complete")
    finally:
        locks[0].release()
    # Keep the stage inode alive elsewhere so the foreign file cannot reuse its number
    # (ext4 does): the private slot is absent and the incoming file is a different inode.
    os.rename(env.private / f"{uid}.part", env.root / ".staging" / "displaced")
    (env.incoming / "Clip (2020).mkv").write_bytes(b"xyz")  # same name, different inode
    _reconcile(env, locks)
    row = _row(env, uid)
    assert row.phase == "finalizing" and row.error == "integrity"
    assert len(_candidates(env)) == 1  # the foreign file is an ordinary drop


class _BarrierLock:
    """Owner lock with a one-shot hook that runs right before an acquisition."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.hook = None

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        hook, self.hook = self.hook, None
        if hook is not None:
            hook()
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


def test_recovery_reads_rows_only_after_taking_the_owner(env):
    owner = _BarrierLock()
    locks = (threading.Lock(), owner)
    with TestClient(_app(env, locks)) as c:
        uid = _create(c, size=12).json()["id"]
        assert _patch(c, uid, 0, b"abcd").json()["offset"] == 4
        acked: list[int] = []
        # A chunk commits and releases the owner just before recovery acquires it.
        owner.hook = lambda: acked.append(_patch(c, uid, 4, b"efgh").json()["offset"])
        _reconcile(env, locks)
        assert acked == [8] and owner.hook is None
        assert _row(env, uid).committed == 8
        assert (env.private / f"{uid}.part").read_bytes() == b"abcdefgh"
        assert _patch(c, uid, 8, b"ijkl").json()["offset"] == 12
        assert (env.private / f"{uid}.part").read_bytes() == b"abcdefghijkl"


def test_expiry_decides_on_the_row_read_under_the_owner(env):
    owner = _BarrierLock()
    locks = (threading.Lock(), owner)
    with TestClient(_app(env, locks)) as c:
        uid = _create(c, size=8).json()["id"]
        assert _patch(c, uid, 0, b"abcd").json()["offset"] == 4
        with storage._tx(env.db, write=True) as db:
            db.execute(
                "UPDATE web_uploads SET expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00.000000Z", uid),
            )
        # The refreshing chunk lands at the barrier: the session is no longer idle.
        owner.hook = lambda: _patch(c, uid, 4, b"efgh")
        _reconcile(env, locks)
        row = _row(env, uid)
        assert row is not None and row.phase == "receiving" and row.committed == 8
        assert (env.private / f"{uid}.part").read_bytes() == b"abcdefgh"


def _finalizing(client, env, locks, name="Clip (2020).mkv") -> str:
    uid = _create(client, name=name, size=3).json()["id"]
    _patch(client, uid, 0, b"xyz")
    assert locks[0].acquire(blocking=False)
    try:
        assert (
            client.post(f"{API}/uploads/{uid}/complete").json()["state"] == "finalizing"
        )
    finally:
        locks[0].release()
    return uid


@pytest.mark.parametrize("change", ["rename", "same_inode_write"])
def test_registration_refuses_a_target_changed_after_the_check(
    client, env, locks, monkeypatch, change
):
    uid = _finalizing(client, env, locks)
    real_scan = uploads.scan_incoming
    target = env.incoming / "Clip (2020).mkv"

    def scan_after_change(mount, *, held):
        monkeypatch.setattr(uploads, "scan_incoming", real_scan)
        if change == "rename":
            target.rename(env.incoming / "Other (2021).mkv")
        else:
            with open(target, "ab") as f:
                f.write(b"!")
        return real_scan(mount, held=held)

    monkeypatch.setattr(uploads, "scan_incoming", scan_after_change)
    _reconcile(env, locks)
    row = _row(env, uid)
    assert row.phase == "finalizing" and row.error == "integrity"
    # The hold stays: the changed inode is never discovered as a fresh drop.
    assert _candidates(env) == []
    _reconcile(env, locks)
    assert _row(env, uid).phase == "finalizing" and _candidates(env) == []


# --- intake holds at every C1 scan site --------------------------------------------


def test_held_identity_excluded_before_grouping_at_every_scan_site(client, env, locks):
    uid = _create(client, name="Clip.mp4", size=3).json()["id"]
    _patch(client, uid, 0, b"xyz")
    assert locks[0].acquire(blocking=False)
    try:
        assert (
            client.post(f"{API}/uploads/{uid}/complete").json()["state"] == "finalizing"
        )
    finally:
        locks[0].release()
    # Simulate the rename having happened, then an external rename of the held file.
    os.rename(env.private / f"{uid}.part", env.incoming / "Clip.renamed.mp4")
    (env.incoming / "Clip.mkv").write_bytes(b"movie")
    (env.incoming / "Clip.srt").write_bytes(b"subs")
    (env.incoming / "Clip.renamed.srt").write_bytes(b"other")
    t0 = datetime(2030, 1, 1, tzinfo=UTC)
    _reconcile_lock, owner = locks
    assert owner.acquire(blocking=False)  # keep the handoff unresolved across passes
    try:
        _reconcile(env, locks, now=t0)
        _reconcile(env, locks, now=t0 + timedelta(seconds=120))
    finally:
        owner.release()
    with storage._tx(env.db) as db:
        files = db.execute(
            "SELECT c.state, f.current_relpath FROM candidates c JOIN candidate_files f"
            " ON f.candidate_id = c.id ORDER BY f.current_relpath"
        ).fetchall()
    paths = [f["current_relpath"] for f in files]
    assert "incoming/Clip.renamed.mp4" not in paths
    states = {f["current_relpath"]: f["state"] for f in files}
    # The unrelated video and its subtitle planned past the stable window (not ambiguous).
    assert states["incoming/Clip.mkv"] != "observing"
    assert "incoming/Clip.srt" in states


# --- concurrency -------------------------------------------------------------------

HANG_GUARD = 10.0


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


async def _drain(*tasks: asyncio.Task) -> None:
    for t in tasks:
        t.cancel()
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), HANG_GUARD)
    owners = list(upload_api._OWNERS)
    if owners:
        await asyncio.wait_for(
            asyncio.gather(*owners, return_exceptions=True), HANG_GUARD
        )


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
            await _drain(first)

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
    assert os.path.getsize(env.private / f"{uid}.part") == 0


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
            await asyncio.gather(route, return_exceptions=True)
            # The owner keeps the upload until its in-flight step returns.
            assert not owners[0].done()
            go.set()
            await asyncio.wait_for(
                asyncio.gather(*owners, return_exceptions=True), HANG_GUARD
            )
        finally:
            go.set()
            await _drain(route)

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
    assert os.path.getsize(env.private / f"{uid}.part") == 0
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
    assert os.path.getsize(env.private / f"{uid}.part") == 8
    monkeypatch.undo()
    with TestClient(app) as c:
        rest = b"abcdefghijkl"[durable:]
        assert _patch(c, uid, durable, rest).json()["offset"] == 12
    assert (env.private / f"{uid}.part").read_bytes() == b"abcdefghijkl"
