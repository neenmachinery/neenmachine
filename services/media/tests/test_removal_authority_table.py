"""One table through the public interface for removals: the confirmed removal route,
the reconcile pass (C1 and both C2 passes), and the manual review queue route, on real
SQLite and a scratch volume.

A `media_removals` row is the only hold: from claim to final commit its members stay
out of C1 grouping, both C2 passes, and the manual queue, and every decision is made on
rows read inside the reconcile gate. Faults and barriers sit at the OS and storage seams
(`os.fsync`, `os.unlink`, `os.rmdir`, the exclusive rename, the SQLite transaction),
never inside the removal module. Barriers are events with a hang guard; no sleeps.
"""

from __future__ import annotations

import asyncio
import errno
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_upload_env import HANG_GUARD, Env, drain, join_or_fail, make_env
from nm_svc_media import removals, storage, upload_api
from nm_svc_media.app import create_app
from nm_svc_media.fs import PosixMediaFilesystem
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinProbeResult,
    JellyfinSearchResult,
)
from nm_svc_media.mount import MountCheckResult
from nm_svc_media.reconciler import reconcile_once

API = "/media/api"
TESTS = Path(__file__).resolve().parent
NAME = "Other (2019).mkv"
HOLDER = "d" * 32


class _NoJellyfin(JellyfinClient):
    def search_movies(self, config, *, title, year):
        return JellyfinSearchResult(ok=True, items=())


def _app(env: Env, reconcile_lock: threading.Lock):
    return create_app(
        config_loader=lambda: env.cfg,
        mount_checker=lambda _c: MountCheckResult(ok=True, layout_verified=True),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable"),
        database=env.db,
        enable_scheduler=False,
        mount_guard_factory=env.guard,
        reconcile_lock=reconcile_lock,
        upload_owner=threading.Lock(),
        upload_body=threading.Lock(),
    )


class Rig:
    def __init__(self, env: Env) -> None:
        self.env = env
        self.reconcile_lock = threading.Lock()
        self.app = _app(env, self.reconcile_lock)
        self._tc = TestClient(self.app, raise_server_exceptions=False)
        self.c = self._tc.__enter__()

    def close(self) -> None:
        self._tc.__exit__(None, None, None)

    def reconcile(self, now: datetime | None = None, *, execute: bool = False):
        return reconcile_once(
            config_loader=lambda: self.env.cfg,
            mount_guard_factory=self.env.guard,
            jellyfin_client=_NoJellyfin(),
            database=self.env.db,
            now_fn=(lambda: now) if now else None,
            execute_plans=execute,
            deliver_outboxes=False,
            lock=self.reconcile_lock,
        )

    def settle_locks(self) -> None:
        """Bounded wait until a worker that outlived its route releases the gate."""
        assert self.reconcile_lock.acquire(timeout=HANG_GUARD)
        self.reconcile_lock.release()


@pytest.fixture
def rig(tmp_path: Path):
    r = Rig(make_env(tmp_path))
    try:
        yield r
    finally:
        r.close()


def _cands(env: Env) -> list[sqlite3.Row]:
    with storage._tx(env.db) as db:
        return db.execute(
            "SELECT c.id, c.state, c.location, f.current_relpath, f.source_ino"
            " FROM candidates c JOIN candidate_files f ON f.candidate_id = c.id"
            " ORDER BY f.current_relpath"
        ).fetchall()


def _past_stable_window(rig: Rig) -> datetime:
    """Two passes a stable window apart."""
    t0 = datetime.now(UTC)
    rig.reconcile(t0)
    rig.reconcile(t0 + timedelta(seconds=120))
    return t0


# --- seams -----------------------------------------------------------------------


@contextmanager
def _patched(obj, name: str, make: Callable):
    real = getattr(obj, name)
    setattr(obj, name, make(real))
    try:
        yield
    finally:
        setattr(obj, name, real)


def _fail_once(pred: Callable[..., bool], exc: BaseException):
    fired = [False]

    def make(real):
        def fn(*a, **k):
            if not fired[0] and pred(*a, **k):
                fired[0] = True
                raise exc
            return real(*a, **k)

        return fn

    return make


class Barrier:
    """Hold one matching call in its worker thread until `go`."""

    def __init__(self, pred: Callable[..., bool]) -> None:
        self.pred = pred
        self.entered = threading.Event()
        self.go = threading.Event()
        self.fired = False

    def make(self, real):
        def fn(*a, **k):
            if not self.fired and self.pred(*a, **k):
                self.fired = True
                self.entered.set()
                assert self.go.wait(HANG_GUARD)
            return real(*a, **k)

        return fn


# --- ASGI cancel harness ------------------------------------------------------------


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


async def _asgi(app, method, path, headers=(), body=b"", *, closed=None):
    """One ASGI request. After its body the receive waits on `closed`, then reports a
    disconnect, so teardown can always end a route that returns to receive."""
    sent = [False]
    closed = closed if closed is not None else asyncio.Event()

    async def receive():
        if not sent[0]:
            sent[0] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await closed.wait()
        return {"type": "http.disconnect"}

    async def send(_m):
        pass

    await app(_scope(method, path, headers), receive, send)


def _cancel_route_during(rig: Rig, barrier: Barrier, method, path, headers, body):
    async def run():
        closed = asyncio.Event()
        route = asyncio.create_task(
            _asgi(rig.app, method, path, headers, body, closed=closed)
        )
        try:
            assert await asyncio.wait_for(
                asyncio.to_thread(barrier.entered.wait, HANG_GUARD), HANG_GUARD + 1
            )
            route.cancel()
            await join_or_fail(route, barrier.go.set, "canceled route")
            barrier.go.set()
            for owner in list(upload_api._OWNERS):
                await join_or_fail(owner, barrier.go.set, "chunk owner")
        finally:
            barrier.go.set()
            closed.set()
            await drain(route)

    asyncio.run(run())
    rig.settle_locks()


def _run_killed(env: Env, flow: str, hook: str, pred) -> None:
    if isinstance(pred, tuple):
        target, name, p = pred
        hook = f"TARGET = {target}\nNAME_ = {name!r}\nPRED = {p}\n" + hook
    else:
        hook = f"PRED = {pred}\n" + hook
    script = f"""
import contextlib, os, sys, threading, uuid
sys.path.insert(0, {str(TESTS)!r})
from pathlib import Path
from fastapi.testclient import TestClient
from media_upload_env import make_app, make_env
from nm_svc_media import storage
from nm_svc_media.fs import PosixMediaFilesystem
NAME = {NAME!r}
env = make_env(Path({str(env.tmp)!r}), init=False)
app = make_app(env, threading.Lock(), threading.Lock())
{hook}
with TestClient(app) as c:
{"".join("    " + line + chr(10) for line in flow.strip().splitlines())}
os._exit(3)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 9, proc.stderr.decode()[-2000:]


# --- rows: the removal hold view at every mutation entry ------------------------


def _seed_plan(rig: Rig, name: str = "Other (2019).mkv") -> tuple[str, int, int]:
    path = rig.env.incoming / name
    path.write_bytes(b"movie")
    rig.t0 = _past_stable_window(rig)
    plans = storage.list_c2_candidates(database=rig.env.db)
    assert len(plans) == 1
    st = os.lstat(path)
    return plans[0][0].id, st.st_dev, st.st_ino


def _place_in_review(rig: Rig) -> tuple[str, int, int, int]:
    cid, dev, ino = _seed_plan(rig)
    rig.reconcile(rig.t0 + timedelta(seconds=180), execute=True)
    detail = storage.get_candidate_detail(cid, database=rig.env.db)
    assert detail.candidate.state == "review"
    return cid, dev, ino, detail.candidate.version


def _hold(rig: Rig, dev: int, ino: int) -> None:
    """A durable unresolved removal of another group (in conflict, so no pass replays
    it) that owns the identity: the exact file at (dev, ino) when one exists."""
    sts = (os.lstat(p) for p in rig.env.root.rglob("*") if p.is_file())
    st = next((st for st in sts if (st.st_dev, st.st_ino) == (dev, ino)), None)
    size, mtime_ns = (5, 1) if st is None else (st.st_size, st.st_mtime_ns)
    with storage._tx(rig.env.db, write=True) as db:
        member = removals.Member(NAME, dev, ino, size, mtime_ns, "0" * 64)
        db.execute(
            "INSERT INTO media_removals VALUES (?, ?, 'claimed', 1, 1, 0, ?, 1, 1,"
            " 'x', 1, 1, ?, 'now', 'now')",
            (HOLDER, "e" * 32, dev, removals.roster_digest("review", "x", [member])),
        )
        db.execute(
            "INSERT INTO media_removal_members VALUES (?, 0, ?, ?, ?, ?, ?, ?)",
            (HOLDER, NAME, dev, ino, size, mtime_ns, "0" * 64),
        )


def _journal(rig: Rig, scope: str, dev: int, ino: int) -> None:
    """`overlap`/`disjoint`: a hold on this identity or another one. `unreadable`: the
    journal cannot be read. `malformed`: a disjoint hold whose member inode was
    written as text with CHECK constraints off; it proves nothing, so it fails closed
    like an unreadable journal."""
    if scope == "unreadable":
        with storage._tx(rig.env.db, write=True) as db:
            db.execute("ALTER TABLE media_removals RENAME TO media_removals_gone")
        return
    _hold(rig, dev, ino if scope == "overlap" else ino + 10_000)
    if scope == "malformed":
        with closing(sqlite3.connect(rig.env.db)) as db, db:
            db.execute("PRAGMA ignore_check_constraints = ON")
            db.execute("UPDATE media_removal_members SET ino = 'i' || ino")


@pytest.mark.parametrize("scope", ["overlap", "disjoint", "unreadable", "malformed"])
def test_c1_leaves_a_held_identity_out_of_grouping(rig: Rig, scope: str):
    path = rig.env.incoming / NAME
    path.write_bytes(b"movie")
    st = os.lstat(path)
    _journal(rig, scope, st.st_dev, st.st_ino)
    _past_stable_window(rig)
    assert path.read_bytes() == b"movie"
    if scope == "disjoint":
        assert [c["current_relpath"] for c in _cands(rig.env)] == [f"incoming/{NAME}"]
    else:
        assert _cands(rig.env) == []


@pytest.mark.parametrize("scope", ["overlap", "disjoint", "unreadable", "malformed"])
def test_c2_plan_respects_the_hold_view(rig: Rig, scope: str):
    cid, dev, ino = _seed_plan(rig)
    before = storage.get_candidate_detail(cid, database=rig.env.db).candidate
    _journal(rig, scope, dev, ino)
    rig.reconcile(rig.t0 + timedelta(seconds=180), execute=True)
    after = storage.get_candidate_detail(cid, database=rig.env.db).candidate
    if scope == "disjoint":
        assert after.state == "review"
        assert not (rig.env.incoming / "Other (2019).mkv").exists()
    else:
        assert (after.state, after.version) == (before.state, before.version)
        assert (rig.env.incoming / "Other (2019).mkv").read_bytes() == b"movie"


@pytest.mark.parametrize("scope", ["overlap", "disjoint", "unreadable", "malformed"])
def test_manual_queue_respects_the_hold_view(rig: Rig, scope: str):
    cid, dev, ino, version = _place_in_review(rig)
    _journal(rig, scope, dev, ino)
    r = rig.c.post(
        f"{API}/candidates/{cid}/import",
        json={"expected_version": version, "title": "Other", "year": 2019},
    )
    after = storage.get_candidate_detail(cid, database=rig.env.db).candidate
    if scope == "disjoint":
        assert r.status_code == 202, r.text
        assert after.state == "queued"
    else:
        assert r.status_code == (409 if scope == "overlap" else 503), r.text
        assert (after.state, after.version) == ("review", version)


# --- rows: confirmed removal (DELETE /candidates/{id}) --------------------------------


def _remove(rig: Rig, cid: str, version: int):
    return rig.c.delete(f"{API}/candidates/{cid}", headers={"if-match": f'"{version}"'})


def _removal_rows(env: Env) -> list[sqlite3.Row]:
    with storage._tx(env.db) as db:
        return db.execute("SELECT * FROM media_removals").fetchall()


def _removed(rig: Rig, cid: str) -> None:
    """The one acceptable end: no group dir, no record, no intent, no slot.

    A review group was never in the library: no Jellyfin refresh is made due.
    """
    assert not (rig.env.root / "review" / cid).exists()
    assert _cands(rig.env) == [] and _removal_rows(rig.env) == []
    assert os.listdir(rig.env.root / ".staging" / ".web-removals") == []
    with storage._tx(rig.env.db) as db:
        assert db.execute("SELECT count(*) FROM library_dirty").fetchone()[0] == 0


def _queue(rig: Rig, cid: str, version: int):
    return rig.c.post(
        f"{API}/candidates/{cid}/import",
        json={"expected_version": version, "title": "Other", "year": 2019},
    )


def test_removal_success(rig: Rig):
    cid, _dev, _ino, version = _place_in_review(rig)
    assert _remove(rig, cid, version).status_code == 204
    _removed(rig, cid)


def test_removal_duplicate_delete(rig: Rig):
    cid, _dev, _ino, version = _place_in_review(rig)
    assert _remove(rig, cid, version).status_code == 204
    assert _remove(rig, cid, version).status_code == 204  # ids are never reused
    _removed(rig, cid)


def test_removal_stale_version_and_held_member(rig: Rig):
    cid, dev, ino, version = _place_in_review(rig)
    r = _remove(rig, cid, version + 1)
    assert (r.status_code, r.json()["code"]) == (409, "version_conflict")
    _hold(rig, dev, ino)  # another removal's intent owns a member: the view refuses
    r = _remove(rig, cid, version)
    assert (r.status_code, r.json()["code"]) == (409, "item_busy")
    assert (rig.env.root / "review" / cid / "Other (2019).mkv").read_bytes() == b"movie"
    assert [row["candidate_id"] for row in _removal_rows(rig.env)] == [HOLDER]


def test_removal_waits_for_a_publishing_upload_of_a_member(rig: Rig):
    """An upload still `publishing` a member's identity settles first: its outcome is
    proven by finding that identity, so the removal refuses until it is settled."""
    cid, dev, ino, version = _place_in_review(rig)
    with storage._tx(rig.env.db, write=True) as db:
        db.execute(
            "INSERT INTO web_uploads (id, client_id, phase, name, size, volume_dev,"
            " file_ino, mtime_ns, final_leaf, updated_at, expires_at) VALUES"
            " (?, ?, 'publishing', ?, 5, ?, ?, 1, ?, 'now', 'later')",
            ("f" * 32, "0" * 36, NAME, dev, ino, NAME),
        )
    r = _remove(rig, cid, version)
    assert (r.status_code, r.json()["code"]) == (409, "item_busy")
    assert (rig.env.root / "review" / cid / NAME).read_bytes() == b"movie"
    assert _removal_rows(rig.env) == []
    with storage._tx(rig.env.db, write=True) as db:
        db.execute("UPDATE web_uploads SET phase = 'complete'")
    assert _remove(rig, cid, version).status_code == 204
    _removed(rig, cid)


def test_removal_foreign_bytes_are_kept(rig: Rig):
    cid, _dev, _ino, version = _place_in_review(rig)
    (rig.env.root / "review" / cid / "notes.txt").write_bytes(b"foreign")
    r = _remove(rig, cid, version)
    assert (r.status_code, r.json()["code"]) == (409, "media_changed")
    group = rig.env.root / "review" / cid
    assert (group / "notes.txt").read_bytes() == b"foreign"
    assert (group / "Other (2019).mkv").read_bytes() == b"movie"
    assert _removal_rows(rig.env) == []  # refused before any claim


def _is_member_unlink(name, *a, **k) -> bool:
    return k.get("dir_fd") is not None and name == "Other (2019).mkv"


def _is_slot_rmdir(name, *a, **k) -> bool:
    return k.get("dir_fd") is not None and len(str(name)) == 32


@pytest.mark.parametrize("where", ["capture", "unlink", "rmdir"])
def test_removal_cancel_at_each_await(rig: Rig, where: str):
    cid, _dev, _ino, version = _place_in_review(rig)
    target, name, pred = {
        "capture": (PosixMediaFilesystem, "rename_exclusive", lambda *a, **k: True),
        "unlink": (os, "unlink", _is_member_unlink),
        "rmdir": (os, "rmdir", _is_slot_rmdir),
    }[where]
    barrier = Barrier(pred)
    headers = [("if-match", f'"{version}"')]
    with _patched(target, name, barrier.make):
        _cancel_route_during(
            rig, barrier, "DELETE", f"{API}/candidates/{cid}", headers, b""
        )
    # The worker owned the whole lifetime: a cancelled request still settles once.
    _removed(rig, cid)
    assert _remove(rig, cid, version).status_code == 204


@pytest.mark.parametrize(
    "where", ["capture", "capture_sync", "unlink", "rmdir", "final_commit"]
)
def test_removal_failure_at_each_step(rig: Rig, where: str):
    cid, _dev, _ino, version = _place_in_review(rig)
    io = OSError(errno.EIO, "io")
    if where == "final_commit":
        ctx = _db_write_fails_on(lambda db: _removal_phase(db) == "captured")
    else:
        target, name, pred = {
            "capture": (PosixMediaFilesystem, "rename_exclusive", lambda *a, **k: True),
            "capture_sync": (os, "fsync", lambda fd: _is_removal_slot_fd(rig, fd)),
            "unlink": (os, "unlink", _is_member_unlink),
            "rmdir": (os, "rmdir", _is_slot_rmdir),
        }[where]
        ctx = _patched(target, name, _fail_once(pred, io))
    with ctx:
        r = _remove(rig, cid, version)
    assert (r.status_code, r.json()["code"]) == (503, "removal_pending"), r.text
    # The intent holds the group: the manual queue leaves it alone until it settles.
    r = _queue(rig, cid, version)
    assert r.status_code == 409, r.text
    # The same confirmed request settles it; nothing else was deleted.
    assert _remove(rig, cid, version).status_code == 204
    _removed(rig, cid)


def _is_removal_slot_fd(rig: Rig, fd: int) -> bool:
    try:
        st = os.fstat(fd)
    except OSError:
        return False
    private = rig.env.root / ".staging" / ".web-removals"
    return private.exists() and st.st_ino == os.lstat(private).st_ino


def _removal_phase(db: sqlite3.Connection) -> str | None:
    row = db.execute("SELECT phase FROM media_removals").fetchone()
    return None if row is None else row[0]


@contextmanager
def _db_write_fails_on(pred: Callable[[sqlite3.Connection], bool]):
    """Roll back the first write transaction whose pre-commit state matches `pred`."""
    real = storage._tx
    fired = [False]

    @contextmanager
    def tx(database=None, *, write=False):
        with real(database, write=write) as db:
            armed = write and not fired[0] and pred(db)
            yield db
            if armed:
                fired[0] = True
                raise sqlite3.OperationalError("disk I/O error")

    storage._tx = tx
    try:
        yield
    finally:
        storage._tx = real


_REMOVE_FLOW = """
c.delete(f"/media/api/candidates/{CID}", headers={"if-match": f'"{VERSION}"'})
"""

# Kill right after a durable removal step: a committed journal state or an FS call.
_REMOVAL_DB_KILL = """
real_tx = storage._tx
@contextlib.contextmanager
def tx(database=None, *, write=False):
    with real_tx(database, write=write) as db:
        yield db
    if write:
        with real_tx(database) as db:
            if PRED(db):
                os._exit(9)
storage._tx = tx
"""

_REMOVAL_FS_KILL = """
real = getattr(TARGET, NAME_)
def killed(*a, **k):
    out = real(*a, **k)
    if PRED(*a, **k):
        os._exit(9)
    return out
setattr(TARGET, NAME_, killed)
"""

_PHASE = "(db.execute('SELECT phase FROM media_removals').fetchone() or [None])[0]"
_REMOVAL_KILLS = {
    "claimed": (_REMOVAL_DB_KILL, f"lambda db: {_PHASE} == 'claimed'"),
    "moved_to_slot": (
        _REMOVAL_FS_KILL,
        ("PosixMediaFilesystem", "rename_exclusive", "lambda *a, **k: True"),
    ),
    "captured": (_REMOVAL_DB_KILL, f"lambda db: {_PHASE} == 'captured'"),
    "member_unlinked": (
        _REMOVAL_FS_KILL,
        ("os", "unlink", "lambda n, *a, **k: k.get('dir_fd') is not None"),
    ),
    "slot_removed": (
        _REMOVAL_FS_KILL,
        ("os", "rmdir", "lambda n, *a, **k: k.get('dir_fd') is not None"),
    ),
    "committed": (
        _REMOVAL_DB_KILL,
        "lambda db: db.execute('SELECT count(*) FROM candidates').fetchone()[0] == 0",
    ),
}


@pytest.mark.parametrize("step", list(_REMOVAL_KILLS))
def test_removal_kill_and_restart_at_each_durable_step(tmp_path: Path, step: str):
    env = make_env(tmp_path)
    rig = Rig(env)
    try:
        cid, _dev, _ino, version = _place_in_review(rig)
    finally:
        rig.close()
    hook, pred = _REMOVAL_KILLS[step]
    flow = _REMOVE_FLOW.replace("{CID}", cid).replace("{VERSION}", str(version))
    _run_killed(env, flow, hook, pred)
    rig = Rig(env)
    try:
        if _removal_rows(env):
            # A durable intent holds the group in the one hold view.
            assert _queue(rig, cid, version).status_code == 409
            plans_before = storage.list_c2_candidates(database=env.db)
            assert all(c.id != cid for c, _p in plans_before)
        # Restart: the next pass replays the intent; the same request then confirms.
        rig.reconcile(execute=True)
        assert _remove(rig, cid, version).status_code == 204
        _removed(rig, cid)
    finally:
        rig.close()
