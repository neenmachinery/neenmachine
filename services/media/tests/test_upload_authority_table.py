"""One table through the public interface: HTTP upload routes, the confirmed removal
route, the reconcile pass, and the manual review queue route, on real SQLite and a
scratch volume.

Each row drives a whole flow and checks the durable outcome. Faults and barriers sit at
the OS and storage seams (`os.pwrite`, `os.fsync`, `os.open`, `os.unlink`, the exclusive
rename, the SQLite transaction), never inside the upload module, so the table holds for
any implementation behind the routes. Barriers are events with a hang guard; no sleeps.
"""

from __future__ import annotations

import asyncio
import errno
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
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
from nm_svc_media import storage, upload_api
from nm_svc_media.fs import PosixMediaFilesystem
from nm_svc_media.jellyfin import JellyfinClient, JellyfinSearchResult
from nm_svc_media.reconciler import reconcile_once

API = "/media/api"
TESTS = Path(__file__).resolve().parent
NAME = "Clip (2020).mkv"


class _NoJellyfin(JellyfinClient):
    def search_movies(self, config, *, title, year):
        return JellyfinSearchResult(ok=True, items=())


class Rig:
    def __init__(self, env: Env, reconcile_lock=None, owner=None) -> None:
        self.env = env
        self.reconcile_lock = reconcile_lock or threading.Lock()
        self.owner = owner or threading.Lock()
        self.app = make_app(env, self.reconcile_lock, self.owner)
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
            upload_owner=self.owner,
        )

    def create(self, size: int = 3, name: str = NAME):
        cid = str(uuid.uuid4())
        return self.c.post(
            f"{API}/uploads", json={"client_id": cid, "name": name, "size": size}
        )

    def patch(self, uid: str, offset: int, data: bytes):
        return self.c.patch(
            f"{API}/uploads/{uid}",
            content=data,
            headers={
                "content-type": "application/octet-stream",
                "upload-offset": str(offset),
                "upload-length": str(len(data)),
            },
        )

    def complete(self, uid: str):
        return self.c.post(f"{API}/uploads/{uid}/complete")

    def delete(self, uid: str):
        return self.c.delete(f"{API}/uploads/{uid}")

    def settle_locks(self) -> None:
        """Bounded wait until a worker that outlived its route releases both locks."""
        for lock in (self.reconcile_lock, self.owner):
            assert lock.acquire(timeout=HANG_GUARD)
            lock.release()


@pytest.fixture
def rig(tmp_path: Path):
    r = Rig(make_env(tmp_path))
    try:
        yield r
    finally:
        r.close()


def _rows(env: Env) -> list[sqlite3.Row]:
    with storage._tx(env.db) as db:
        return db.execute("SELECT * FROM web_uploads").fetchall()


def _row(env: Env, uid: str):
    with storage._tx(env.db) as db:
        return db.execute("SELECT * FROM web_uploads WHERE id = ?", (uid,)).fetchone()


def _cands(env: Env) -> list[sqlite3.Row]:
    with storage._tx(env.db) as db:
        return db.execute(
            "SELECT c.id, c.state, c.location, f.current_relpath, f.source_ino"
            " FROM candidates c JOIN candidate_files f ON f.candidate_id = c.id"
            " ORDER BY f.current_relpath"
        ).fetchall()


def _slot(env: Env, uid: str) -> Path:
    return env.private / f"{uid}.part"


def _past_stable_window(rig: Rig) -> datetime:
    """Two passes a stable window apart (inside the 24 h idle expiry)."""
    t0 = datetime.now(UTC)
    rig.reconcile(t0)
    rig.reconcile(t0 + timedelta(seconds=120))
    return t0


def _finished(rig: Rig, uid: str, data: bytes = b"xyz") -> None:
    """The one acceptable end of a completed upload: one candidate, our bytes, no hold."""
    row = _row(rig.env, uid)
    assert row is not None and row["phase"] == "complete"
    cands = _cands(rig.env)
    assert [(c["id"], c["current_relpath"]) for c in cands] == [
        (row["candidate_id"], f"incoming/{NAME}")
    ]
    assert (rig.env.incoming / NAME).read_bytes() == data
    assert os.listdir(rig.env.private) == []


def _drive_to_complete(rig: Rig, uid: str, data: bytes = b"xyz") -> None:
    """Resume from the authoritative state (what the browser does), then settle."""
    row = _row(rig.env, uid)
    assert row is not None
    if row["phase"] == "receiving" and row["committed"] < len(data):
        r = rig.patch(uid, row["committed"], data[row["committed"] :])
        assert r.status_code == 200, r.text
    if _row(rig.env, uid)["phase"] != "complete":
        assert rig.complete(uid).status_code == 200
    rig.reconcile()
    _finished(rig, uid, data)


def _aborted(rig: Rig, uid: str) -> None:
    assert _row(rig.env, uid) is None
    assert os.listdir(rig.env.private) == []
    assert os.listdir(rig.env.incoming) == []
    assert _cands(rig.env) == []


# --- seams -----------------------------------------------------------------------


@contextmanager
def _patched(obj, name: str, make: Callable):
    real = getattr(obj, name)
    setattr(obj, name, make(real))
    try:
        yield
    finally:
        setattr(obj, name, real)


def _is_stage_fd(fd: int) -> bool:
    try:
        st = os.fstat(fd)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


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


def _stage_open(name, flags, *a, **k) -> bool:
    return (
        isinstance(name, str)
        and name.endswith(".part")
        and flags & os.O_RDWR == os.O_RDWR
        and not flags & os.O_CREAT
    )


@contextmanager
def _db_write_fails(*, after_commit: bool):
    real = storage._tx
    fired = [False]

    @contextmanager
    def tx(database=None, *, write=False):
        with real(database, write=write) as db:
            yield db
            if write and not after_commit and not fired[0]:
                fired[0] = True
                raise sqlite3.OperationalError("disk I/O error")
        if write and after_commit and not fired[0]:
            fired[0] = True
            raise sqlite3.OperationalError("disk I/O error")

    storage._tx = tx
    try:
        yield
    finally:
        storage._tx = real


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


# --- rows: success and duplicate input ------------------------------------------------


def test_success(rig: Rig):
    uid = rig.create().json()["id"]
    assert rig.patch(uid, 0, b"xyz").json()["offset"] == 3
    assert rig.complete(uid).json()["state"] == "complete"
    _finished(rig, uid)


def test_duplicate_patch(rig: Rig):
    uid = rig.create(size=6).json()["id"]
    assert rig.patch(uid, 0, b"abc").status_code == 200
    again = rig.patch(uid, 0, b"abc")
    assert again.status_code == 409 and again.json()["offset"] == 3
    assert _slot(rig.env, uid).read_bytes() == b"abc"


def test_duplicate_complete(rig: Rig):
    uid = rig.create().json()["id"]
    rig.patch(uid, 0, b"xyz")
    first = rig.complete(uid).json()
    second = rig.complete(uid)
    assert second.status_code == 200
    assert second.json()["candidate_id"] == first["candidate_id"] is not None
    _finished(rig, uid)


def test_duplicate_delete(rig: Rig):
    uid = rig.create(size=6).json()["id"]
    rig.patch(uid, 0, b"abc")
    assert rig.delete(uid).status_code == 204
    assert rig.delete(uid).status_code == 204
    _aborted(rig, uid)


# --- rows: cancel at each await ------------------------------------------------------


def _patch_headers(offset: int, length: int):
    return [
        ("content-type", "application/octet-stream"),
        ("upload-offset", str(offset)),
        ("upload-length", str(length)),
    ]


@pytest.mark.parametrize(
    "where", ["patch_open", "patch_write", "patch_sync", "complete", "abort"]
)
def test_cancel_at_each_await(rig: Rig, where: str):
    uid = rig.create(size=8 if where.startswith("patch") else 3).json()["id"]
    path = f"{API}/uploads/{uid}"
    if where.startswith("patch"):
        target, name, pred = {
            "patch_open": (os, "open", _stage_open),
            "patch_write": (os, "pwrite", lambda *a, **k: True),
            "patch_sync": (os, "fsync", lambda fd: _is_stage_fd(fd)),
        }[where]
        barrier = Barrier(pred)
        with _patched(target, name, barrier.make):
            _cancel_route_during(
                rig, barrier, "PATCH", path, _patch_headers(0, 8), b"abcdefgh"
            )
        row = _row(rig.env, uid)
        # The durable offset alone decides; the file never holds an uncommitted tail.
        assert os.path.getsize(_slot(rig.env, uid)) == row["committed"]
        assert row["committed"] == (8 if where == "patch_sync" else 0)
        _drive_to_complete(rig, uid, b"abcdefgh")
        return
    rig.patch(uid, 0, b"xyz")
    if where == "complete":
        barrier = Barrier(lambda *a, **k: True)
        with _patched(PosixMediaFilesystem, "rename_exclusive", barrier.make):
            _cancel_route_during(rig, barrier, "POST", f"{path}/complete", [], b"")
        rig.reconcile()
        _finished(rig, uid)
    else:
        barrier = Barrier(lambda name, *a, **k: str(name).endswith(".part"))
        with _patched(os, "unlink", barrier.make):
            _cancel_route_during(rig, barrier, "DELETE", path, [], b"")
        rig.reconcile()
        _aborted(rig, uid)


# --- rows: failure at each step ---------------------------------------------------------


def test_failure_write(rig: Rig):
    uid = rig.create().json()["id"]
    with _patched(os, "pwrite", _fail_once(lambda *a: True, OSError(errno.EIO, "io"))):
        assert rig.patch(uid, 0, b"xyz").status_code == 503
    assert _row(rig.env, uid)["committed"] == 0
    assert os.path.getsize(_slot(rig.env, uid)) == 0
    _drive_to_complete(rig, uid)


def test_failure_fsync(rig: Rig):
    uid = rig.create().json()["id"]
    with _patched(os, "fsync", _fail_once(_is_stage_fd, OSError(errno.EIO, "io"))):
        assert rig.patch(uid, 0, b"xyz").status_code == 503
    assert _row(rig.env, uid)["committed"] == 0
    assert os.path.getsize(_slot(rig.env, uid)) == 0
    _drive_to_complete(rig, uid)


def test_failure_db_commit_unknown_outcome_committed(rig: Rig):
    uid = rig.create().json()["id"]
    with _db_write_fails(after_commit=True):
        r = rig.patch(uid, 0, b"xyz")
    assert r.status_code == 200 and r.json()["offset"] == 3
    _drive_to_complete(rig, uid)


def test_failure_db_commit_rolled_back(rig: Rig):
    uid = rig.create().json()["id"]
    with _db_write_fails(after_commit=False):
        assert rig.patch(uid, 0, b"xyz").status_code == 503
    assert _row(rig.env, uid)["committed"] == 0
    assert os.path.getsize(_slot(rig.env, uid)) == 0
    _drive_to_complete(rig, uid)


def test_failure_rename(rig: Rig):
    uid = rig.create().json()["id"]
    rig.patch(uid, 0, b"xyz")
    fail = _fail_once(lambda *a: True, OSError(errno.EIO, "io"))
    with _patched(PosixMediaFilesystem, "rename_exclusive", fail):
        r = rig.complete(uid)
    assert r.status_code in (200, 503), r.text
    row = _row(rig.env, uid)
    assert row["phase"] == "finalizing"
    assert _slot(rig.env, uid).read_bytes() == b"xyz" and _cands(rig.env) == []
    rig.reconcile()
    _finished(rig, uid)


def test_failure_registration(rig: Rig):
    uid = rig.create().json()["id"]
    rig.patch(uid, 0, b"xyz")
    fail = _fail_once(lambda *a, **k: True, sqlite3.OperationalError("disk I/O error"))
    with _patched(storage, "insert_observing_group", fail):
        r = rig.complete(uid)
    assert r.status_code in (200, 503), r.text
    assert _row(rig.env, uid)["phase"] == "finalizing"
    # The renamed file stays held: never an ordinary drop.
    _past_stable_window(rig)
    _finished(rig, uid)


# --- rows: process kill and restart at each durable step ------------------------------

_COMPLETE_FLOW = """
cid = str(uuid.uuid4())
uid = c.post("/media/api/uploads", json={"client_id": cid, "name": NAME, "size": 3}).json()["id"]
c.patch(f"/media/api/uploads/{uid}", content=b"xyz", headers={
    "content-type": "application/octet-stream", "upload-offset": "0", "upload-length": "3"})
c.post(f"/media/api/uploads/{uid}/complete")
"""

_ABORT_FLOW = """
cid = str(uuid.uuid4())
uid = c.post("/media/api/uploads", json={"client_id": cid, "name": NAME, "size": 6}).json()["id"]
c.patch(f"/media/api/uploads/{uid}", content=b"abc", headers={
    "content-type": "application/octet-stream", "upload-offset": "0", "upload-length": "3"})
c.delete(f"/media/api/uploads/{uid}")
"""

# Kill right after a durable step: a committed journal state, or a completed FS call.
_DB_KILL = """
real_tx = storage._tx
@contextlib.contextmanager
def tx(database=None, *, write=False):
    with real_tx(database, write=write) as db:
        yield db
    if write:
        with real_tx(database) as db:
            rows = db.execute("SELECT * FROM web_uploads").fetchall()
        if any(PRED(r) for r in rows):
            os._exit(9)
storage._tx = tx
"""

_FS_KILL = """
real = getattr(TARGET, NAME_)
def killed(*a, **k):
    out = real(*a, **k)
    if PRED(*a):
        os._exit(9)
    return out
setattr(TARGET, NAME_, killed)
"""

# The abort intent is durable once the partial is journaled as aborted (a tombstone, or
# the earlier `aborting` row).
_ABORT_KILL = """
real_tx = storage._tx
@contextlib.contextmanager
def tx(database=None, *, write=False):
    with real_tx(database, write=write) as db:
        yield db
    if write:
        with real_tx(database) as db:
            try:
                tomb = db.execute("SELECT 1 FROM upload_tombstones").fetchone()
            except Exception:
                tomb = None
            row = db.execute("SELECT 1 FROM web_uploads WHERE phase = 'aborting'").fetchone()
        if tomb is not None or row is not None:
            os._exit(9)
storage._tx = tx
"""

_KILLS = {
    "create_intent": (_COMPLETE_FLOW, _DB_KILL, "lambda r: r['phase'] == 'creating'"),
    "slot_recorded": (
        _COMPLETE_FLOW,
        _DB_KILL,
        "lambda r: r['phase'] == 'receiving' and r['committed'] == 0",
    ),
    "bytes_written": (_COMPLETE_FLOW, _FS_KILL, ("os", "pwrite", "lambda *a: True")),
    "offset_committed": (
        _COMPLETE_FLOW,
        _DB_KILL,
        "lambda r: r['phase'] == 'receiving' and r['committed'] == 3",
    ),
    "finalizing_intent": (
        _COMPLETE_FLOW,
        _DB_KILL,
        "lambda r: r['phase'] == 'finalizing'",
    ),
    "renamed": (
        _COMPLETE_FLOW,
        _FS_KILL,
        ("PosixMediaFilesystem", "rename_exclusive", "lambda *a: True"),
    ),
    "abort_intent": (_ABORT_FLOW, _ABORT_KILL, None),
    "unlinked": (
        _ABORT_FLOW,
        _FS_KILL,
        ("os", "unlink", "lambda n, *a: str(n).endswith('.part')"),
    ),
}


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


@pytest.mark.parametrize("step", list(_KILLS))
def test_process_kill_and_restart_at_each_durable_step(tmp_path: Path, step: str):
    env = make_env(tmp_path)
    flow, hook, pred = _KILLS[step]
    _run_killed(env, flow, hook, pred)
    rig = Rig(env)
    try:
        (row,) = _rows(env) or [None]
        if flow is _ABORT_FLOW:
            rig.reconcile()
            if row is not None and _row(env, row["id"]) is not None:
                assert rig.delete(row["id"]).status_code == 204
            assert _rows(env) == []
            _aborted(rig, row["id"] if row is not None else "0" * 32)
            return
        # Until settled the bytes are held: never discovered as an ordinary drop.
        _past_stable_window(rig)
        assert [
            c for c in _cands(env) if _row(env, row["id"])["phase"] != "complete"
        ] == []
        _drive_to_complete(rig, row["id"])
    finally:
        rig.close()


# --- rows: stage moved into incoming/, then cancel or expiry -------------------------


@pytest.mark.parametrize("how", ["cancel", "expiry"])
def test_stage_moved_into_incoming_never_becomes_a_drop(rig: Rig, how: str):
    uid = rig.create(size=8).json()["id"]
    assert rig.patch(uid, 0, b"abcd").status_code == 200
    os.rename(_slot(rig.env, uid), rig.env.incoming / "Moved (2020).mkv")
    if how == "cancel":
        assert rig.delete(uid).status_code == 409
    else:
        with storage._tx(rig.env.db, write=True) as db:
            db.execute(
                "UPDATE web_uploads SET expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00.000000Z", uid),
            )
    _past_stable_window(rig)
    row = _row(rig.env, uid)
    assert row is not None and row["phase"] != "complete"  # hold and evidence kept
    assert _cands(rig.env) == []
    assert (rig.env.incoming / "Moved (2020).mkv").read_bytes() == b"abcd"


# --- rows: an aborted partial is a durable tombstone, never retired by absence --------


def _tombstones(env: Env) -> list[sqlite3.Row]:
    with storage._tx(env.db) as db:
        try:
            return db.execute("SELECT * FROM upload_tombstones").fetchall()
        except sqlite3.OperationalError:
            return []  # no tombstone table: nothing is kept


def _admitted_inos(env: Env) -> set[int]:
    return {c["source_ino"] for c in _cands(env)}


def _killed_partial(env: Env) -> Path:
    """Kill right after the abort intent commits; return the surviving partial."""
    _run_killed(env, *_KILLS["abort_intent"])
    (part,) = env.private.glob("*.part")
    assert part.read_bytes() == b"abc"
    return part


def _mover(watched: int, src: Path, dst: Path):
    """Another writer (Finder) renames `src` to `dst` just as `watched` is listed."""

    def make(real):
        def listdir(path=None):
            if path is None:
                return real()
            if (
                isinstance(path, int)
                and os.fstat(path).st_ino == watched
                and src.exists()
            ):
                os.rename(src, dst)
            return real(path)

        return listdir

    return make


def test_partial_moved_between_listings_after_abort_intent_is_never_a_drop(
    tmp_path: Path,
):
    """(a) kill at the abort intent; the partial moves review/ -> incoming/ while a
    pass lists the tree. No pass ever admits that identity."""
    env = make_env(tmp_path)
    part = _killed_partial(env)
    ino = part.stat().st_ino
    review = env.incoming.parent / "review"
    reviewed = review / "Moved (2020).mkv"
    target = env.incoming / reviewed.name
    os.rename(part, reviewed)
    rig = Rig(env)
    try:
        with _patched(os, "listdir", _mover(review.stat().st_ino, reviewed, target)):
            rig.reconcile()
        if reviewed.exists():  # the writer finishes the move after the pass
            os.rename(reviewed, target)
        assert ino not in _admitted_inos(env), "aborted partial admitted as a drop"
        t0 = _past_stable_window(rig)
        rig.reconcile(t0 + timedelta(seconds=600))
        assert ino not in _admitted_inos(env), "aborted partial admitted as a drop"
        assert target.read_bytes() == b"abc"
        lib = rig.c.get(f"{API}/library").json()
        assert [(i["state"], i["title"]) for i in lib["review"]["items"]] == [
            ("incomplete", target.name)
        ]
    finally:
        rig.close()


def _fail_review_listing(review_ino: int):
    def make(real):
        def listdir(path=None):
            if isinstance(path, int) and os.fstat(path).st_ino == review_ino:
                raise OSError(errno.EIO, "unreadable")
            return real(path) if path is not None else real()

        return listdir

    return make


def test_cancel_with_unreadable_review_still_excludes_a_moved_partial(rig: Rig):
    """(b) review/ cannot be enumerated and the partial leaves its slot name at the
    unlink: cancel answers 204 and the partial is still never admitted."""
    uid = rig.create(size=6).json()["id"]
    assert rig.patch(uid, 0, b"abc").status_code == 200
    slot = _slot(rig.env, uid)
    ino = slot.stat().st_ino
    target = rig.env.incoming / "Moved (2020).mkv"
    review_ino = (rig.env.incoming.parent / "review").stat().st_ino

    def moving_unlink(real):
        def unlink(name, *a, **k):
            if str(name).endswith(".part") and slot.exists():
                os.rename(slot, target)
            return real(name, *a, **k)

        return unlink

    with (
        _patched(os, "listdir", _fail_review_listing(review_ino)),
        _patched(os, "unlink", moving_unlink),
    ):
        r = rig.delete(uid)
    assert r.status_code == 204, r.text
    assert _row(rig.env, uid) is None
    t0 = _past_stable_window(rig)
    rig.reconcile(t0 + timedelta(seconds=600))
    assert ino not in _admitted_inos(rig.env), "aborted partial admitted as a drop"
    assert target.read_bytes() == b"abc"
    assert rig.delete(uid).status_code == 204  # idempotent


def test_reused_inode_with_new_size_and_mtime_is_admitted(tmp_path: Path):
    """(c) the same inode with a different size and mtime is a different file."""
    env = make_env(tmp_path)
    part = _killed_partial(env)
    ino = part.stat().st_ino
    target = env.incoming / "Moved (2020).mkv"
    os.rename(part, target)
    rig = Rig(env)
    try:
        rig.reconcile()
        assert ino not in _admitted_inos(env)
        st = target.stat()
        with open(target, "ab") as f:
            f.write(b"def")
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        assert target.stat().st_ino == ino
        _past_stable_window(rig)
        assert ino in _admitted_inos(env), "a changed file was excluded as the partial"
        assert _tombstones(env) == []
    finally:
        rig.close()


@pytest.mark.parametrize("how", ["cancel", "replay"])
def test_verified_unlink_retires_the_tombstone_and_replay_is_idempotent(
    tmp_path: Path, how: str
):
    """(d) our own verified unlink is the positive event that ends a tombstone."""
    env = make_env(tmp_path)
    if how == "replay":
        _killed_partial(env)
    rig = Rig(env)
    try:
        if how == "cancel":
            uid = rig.create(size=6).json()["id"]
            assert rig.patch(uid, 0, b"abc").status_code == 200
            assert rig.delete(uid).status_code == 204
            assert rig.delete(uid).status_code == 204
        for _ in range(2):
            rig.reconcile()
            assert _rows(env) == []
            assert os.listdir(env.private) == []
            assert _tombstones(env) == []
            assert _cands(env) == []
    finally:
        rig.close()


def test_tombstone_is_not_dropped_by_absence(tmp_path: Path):
    """The slot is gone and intake cannot be listed: the tombstone stays."""
    env = make_env(tmp_path)
    part = _killed_partial(env)
    os.unlink(part)
    rig = Rig(env)
    try:

        def unreadable(real):
            def listdir(path=None):
                if isinstance(path, int):
                    raise OSError(errno.EIO, "unreadable")
                return real(path) if path is not None else real()

            return listdir

        with _patched(os, "listdir", unreadable):
            rig.reconcile()
        rig.reconcile()
        assert len(_tombstones(env)) == 1, "tombstone dropped by absence"
    finally:
        rig.close()


# --- rows: hold view at every mutation entry ------------------------------------------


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
    """A durable unresolved upload that owns the identity (as restored or moved)."""
    hid = uuid.uuid4().hex
    with storage._tx(rig.env.db, write=True) as db:
        db.execute(
            "INSERT INTO web_uploads (id, client_id, phase, name, size, committed, slot,"
            " volume_dev, parent_ino, stage_ino, created_at, updated_at, expires_at)"
            " VALUES (?, ?, 'receiving', 'Held (2020).mkv', 9, 4, ?, ?, 0, ?, ?, ?, ?)",
            (
                hid,
                str(uuid.uuid4()),
                f"{hid}.part",
                dev,
                ino,
                "2030-01-01T00:00:00.000000Z",
                "2030-01-01T00:00:00.000000Z",
                "2999-01-01T00:00:00.000000Z",
            ),
        )


def _journal_unreadable(rig: Rig) -> None:
    with storage._tx(rig.env.db, write=True) as db:
        db.execute("ALTER TABLE web_uploads RENAME TO web_uploads_gone")


@pytest.mark.parametrize("scope", ["overlap", "disjoint", "unreadable"])
def test_c2_plan_respects_the_hold_view(rig: Rig, scope: str):
    cid, dev, ino = _seed_plan(rig)
    before = storage.get_candidate_detail(cid, database=rig.env.db).candidate
    if scope == "unreadable":
        _journal_unreadable(rig)
    else:
        _hold(rig, dev, ino if scope == "overlap" else ino + 10_000)
    rig.reconcile(rig.t0 + timedelta(seconds=180), execute=True)
    after = storage.get_candidate_detail(cid, database=rig.env.db).candidate
    if scope == "disjoint":
        assert after.state == "review"
        assert not (rig.env.incoming / "Other (2019).mkv").exists()
    else:
        assert (after.state, after.version) == (before.state, before.version)
        assert (rig.env.incoming / "Other (2019).mkv").read_bytes() == b"movie"


@pytest.mark.parametrize("scope", ["overlap", "disjoint", "unreadable"])
def test_manual_queue_respects_the_hold_view(rig: Rig, scope: str):
    cid, dev, ino, version = _place_in_review(rig)
    if scope == "unreadable":
        _journal_unreadable(rig)
    else:
        _hold(rig, dev, ino if scope == "overlap" else ino + 10_000)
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


# --- row: reserve drops between preflight and write -----------------------------------


def test_reserve_drop_between_preflight_and_write(rig: Rig):
    uid = rig.create(size=8).json()["id"]
    assert rig.patch(uid, 0, b"abcd").status_code == 200

    class Drop:
        """Free space is fine at the preflight, then falls to reserve - 1."""

        def __init__(self) -> None:
            self.reads = 0

        def __getitem__(self, _i):
            self.reads += 1
            return 10**12 if self.reads == 1 else RESERVE - 1

    rig.env.free = Drop()
    r = rig.patch(uid, 4, b"efgh")
    assert r.status_code == 507, r.text
    assert _row(rig.env, uid)["committed"] == 4
    assert _slot(rig.env, uid).read_bytes() == b"abcd"


# --- companion owned by another candidate ------------------------------------------------


def test_companion_owned_by_another_candidate_keeps_the_hold(rig: Rig):
    """The handoff group is never narrowed to the video: it waits for the other owner."""
    srt = rig.env.incoming / "Clip (2020).srt"
    srt.write_bytes(b"subs")
    t0 = datetime.now(UTC)
    rig.reconcile(t0)  # an active candidate now owns the subtitle
    (owner,) = _cands(rig.env)
    assert owner["current_relpath"] == "incoming/Clip (2020).srt"
    uid = rig.create().json()["id"]
    rig.patch(uid, 0, b"xyz")
    r = rig.complete(uid)
    assert r.status_code == 200 and r.json()["state"] == "finalizing"
    row = _row(rig.env, uid)
    assert row["phase"] == "finalizing" and row["error"] == "busy"
    assert [c["id"] for c in _cands(rig.env)] == [owner["id"]]
    # The other owner moves on (its plan places the subtitle in review); then the
    # handoff registers the video's own normal group.
    rig.reconcile(t0 + timedelta(seconds=120), execute=True)
    rig.reconcile(t0 + timedelta(seconds=180), execute=True)
    rig.reconcile(t0 + timedelta(seconds=240), execute=True)
    row = _row(rig.env, uid)
    assert row["phase"] == "complete"
    mine = [c for c in _cands(rig.env) if c["id"] == row["candidate_id"]]
    # One member, the video: the subtitle stayed with its own owner.
    assert len(mine) == 1 and mine[0]["current_relpath"].endswith(NAME)


# --- row: the decision is made on the row read at acquisition --------------------------


class _AcquireHook:
    """Runs one shared hook right before the first acquisition of any wrapped lock."""

    def __init__(self) -> None:
        self.hook: Callable[[], None] | None = None

    def wrap(self):
        shared, lock = self, threading.Lock()

        class _Lock:
            def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
                hook, shared.hook = shared.hook, None
                if hook is not None:
                    hook()
                return lock.acquire(blocking, timeout)

            def release(self) -> None:
                lock.release()

            def locked(self) -> bool:
                return lock.locked()

        return _Lock()


def test_cancel_decides_on_the_row_read_after_acquisition(tmp_path: Path):
    """A handoff that completes just before the cancel takes its locks wins."""
    hooks = _AcquireHook()
    rig = Rig(make_env(tmp_path), hooks.wrap(), hooks.wrap())
    try:
        uid = rig.create().json()["id"]
        rig.patch(uid, 0, b"xyz")
        hooks.hook = lambda: rig.complete(uid)
        r = rig.delete(uid)
        assert hooks.hook is None
        assert r.status_code == 409 and r.json()["code"] == "already_complete", r.text
        _finished(rig, uid)
    finally:
        rig.close()


# --- rows: confirmed removal (DELETE /candidates/{id}) --------------------------------
#
# The removal shares the reconcile gate and the one hold view: its intent's members are
# in the view from claim to final commit, so C2 and the manual queue leave the group
# alone, and every decision is made on rows read inside the gate.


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


def test_removal_stale_version_and_upload_hold(rig: Rig):
    cid, dev, ino, version = _place_in_review(rig)
    r = _remove(rig, cid, version + 1)
    assert (r.status_code, r.json()["code"]) == (409, "version_conflict")
    _hold(rig, dev, ino)  # an upload intent owns a member: the hold view refuses
    r = _remove(rig, cid, version)
    assert (r.status_code, r.json()["code"]) == (409, "item_busy")
    assert (rig.env.root / "review" / cid / "Other (2019).mkv").read_bytes() == b"movie"
    assert _removal_rows(rig.env) == []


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


# --- row: a PATCH reply is the receipt of its own commit ---------------------------------


class _ReleaseHook:
    """The owner lock, plus one armed step run in the releasing thread right after a
    release: another request landing exactly at the PATCH response boundary."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.after: Callable[[], None] | None = None

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()
        step, self.after = self.after, None
        if step is not None:
            step()


@pytest.mark.parametrize("crossing", ["delete", "complete"])
def test_patch_reply_is_the_receipt_of_its_own_commit(tmp_path: Path, crossing: str):
    owner = _ReleaseHook()
    rig = Rig(make_env(tmp_path), owner=owner)
    try:
        size = 6 if crossing == "delete" else 3
        uid = rig.create(size=size).json()["id"]
        seen: list[int] = []

        def cross() -> None:
            r = rig.delete(uid) if crossing == "delete" else rig.complete(uid)
            seen.append(r.status_code)

        owner.after = cross
        reply = rig.patch(uid, 0, b"abc")
        assert seen == [204 if crossing == "delete" else 200]
        assert reply.status_code == 200, reply.text
        body = reply.json()
        assert (body["state"], body["offset"], body["size"], body["candidate_id"]) == (
            "receiving",
            3,
            size,
            None,
        )
        after = _row(rig.env, uid)
        if crossing == "delete":
            assert after is None
        else:
            assert after["phase"] == "complete"
            assert body["expires_at"] != after["expires_at"]
    finally:
        rig.close()


# --- abort by client UUID: lookup is not admission -----------------------------------


def _slot_create(name, flags, *a, **k) -> bool:
    return isinstance(name, str) and name.endswith(".part") and bool(flags & os.O_CREAT)


def test_enospc_after_the_durable_intent_is_aborted_by_client_uuid(rig: Rig):
    """The create intent commits, then the slot create hits ENOSPC: every POST of the
    same UUID answers 507, so the id is never learned. DELETE by the client UUID still
    resolves the row under reconcile → owner without creating the slot."""
    cid = str(uuid.uuid4())
    body = {"client_id": cid, "name": NAME, "size": 3}
    enospc = OSError(errno.ENOSPC, "No space left on device")

    def always(real):
        def fn(*a, **k):
            if _slot_create(*a, **k):
                raise enospc
            return real(*a, **k)

        return fn

    with _patched(os, "open", always):
        for _ in range(2):
            r = rig.c.post(f"{API}/uploads", json=body)
            assert (r.status_code, r.json()["code"]) == (507, "space_reserve")
        assert [row["phase"] for row in _rows(rig.env)] == ["creating"]
        r = rig.c.delete(f"{API}/uploads/by-client/{cid}")
        assert r.status_code == 204, r.text
    assert _rows(rig.env) == []
    assert os.listdir(rig.env.private) == []
    with storage._tx(rig.env.db) as db:
        assert db.execute("SELECT count(*) FROM upload_tombstones").fetchone()[0] == 0
    # Unknown UUIDs and a repeat are already settled.
    assert rig.c.delete(f"{API}/uploads/by-client/{cid}").status_code == 204
    r = rig.c.delete(f"{API}/uploads/by-client/not-a-uuid")
    assert r.status_code == 400


def test_abort_by_client_uuid_tombstones_a_received_partial(rig: Rig):
    cid = str(uuid.uuid4())
    r = rig.c.post(f"{API}/uploads", json={"client_id": cid, "name": NAME, "size": 6})
    uid = r.json()["id"]
    assert rig.patch(uid, 0, b"abc").status_code == 200
    assert rig.c.delete(f"{API}/uploads/by-client/{cid}").status_code == 204
    _aborted(rig, uid)


def test_held_partial_seen_in_intake_shows_as_incomplete_and_pages_with_review(
    rig: Rig,
):
    """A partial someone moved out of the private stage into incoming/ keeps its hold
    and shows in the review section, paged with the review keyset."""
    uid = rig.create(size=6).json()["id"]
    assert rig.patch(uid, 0, b"abc").status_code == 200
    moved = rig.env.incoming / "Moved (2020).mkv"
    _slot(rig.env, uid).rename(moved)
    (rig.env.incoming / "Drop (1999).mkv").write_bytes(b"drop")
    t0 = _past_stable_window(rig)
    rig.reconcile(t0 + timedelta(seconds=600))
    assert [c["current_relpath"] for c in _cands(rig.env)] == [
        "incoming/Drop (1999).mkv"
    ]
    seen: list[tuple[str, str]] = []
    after = None
    for _ in range(4):
        q = f"{API}/library?limit=1" + (f"&review_after={after}" if after else "")
        page = rig.c.get(q).json()["review"]
        seen += [(i["state"], i["title"]) for i in page["items"]]
        after = page["next_after"]
        if after is None:
            break
    assert ("incomplete", moved.name) in seen
    assert len(seen) == len(set(seen))
    assert _row(rig.env, uid) is not None, "the hold was weakened"
