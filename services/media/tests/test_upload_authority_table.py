"""One table through the public interface: the HTTP upload routes and C1/C2 reconcile,
on real SQLite and a scratch volume.

The rule under test: a partial upload is never importable by name, in any release.
While it receives it is a dot-file with a non-media extension in the private upload
dir; only `complete` renames the verified full file into `incoming/`, where ordinary
C1 discovery imports it. No sleeps; every async wait has a hang guard.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from media_upload_env import Env, make_app, make_env
from nm_svc_media import links, storage, uploads
from nm_svc_media.discovery import Holds, classify_filename, scan_incoming
from nm_svc_media.fs import PosixMediaFilesystem
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinMovieItem,
    JellyfinMovieMatch,
    JellyfinMoviePage,
    JellyfinSearchResult,
)
from nm_svc_media.reconciler import reconcile_once

API = "/media/api"
TESTS = Path(__file__).resolve().parent
NAME = "Clip (2020).mkv"
ITEM = "c" * 32


class _Jellyfin(JellyfinClient):
    """One exact metadata match for the test title; native items by path."""

    def __init__(self, items: tuple[JellyfinMovieItem, ...] = ()) -> None:
        super().__init__()
        self.items = items

    def search_movies(self, config, *, title, year):
        return JellyfinSearchResult(
            ok=True, items=(JellyfinMovieMatch(title=title, year=year),)
        )

    def find_movies(self, config, *, search_term, limit):
        hits = tuple(i for i in self.items if search_term.lower() in i.path.lower())
        return JellyfinMoviePage(
            ok=True, items=hits[:limit], total=len(hits), raw_count=len(hits[:limit])
        )


class Rig:
    def __init__(self, env: Env) -> None:
        self.env = env
        self.owner = threading.Lock()
        self.body = threading.Lock()
        self.start()

    def start(self) -> None:
        """A fresh process start: lifespan runs the startup sweep."""
        self._tc = TestClient(
            make_app(self.env, self.owner, self.body), raise_server_exceptions=False
        )
        self.c = self._tc.__enter__()

    def close(self) -> None:
        self._tc.__exit__(None, None, None)

    def restart(self) -> None:
        self.close()
        self.start()

    def reconcile(self, now: datetime, *, execute: bool = False, jf=None):
        return reconcile_once(
            config_loader=lambda: self.env.cfg,
            mount_guard_factory=self.env.guard,
            jellyfin_client=jf or _Jellyfin(),
            database=self.env.db,
            now_fn=lambda: now,
            execute_plans=execute,
            deliver_outboxes=False,
        )

    def create(self, size: int, *, cid: str | None = None, name: str = NAME):
        return self.c.post(
            f"{API}/uploads",
            json={"client_id": cid or str(uuid.uuid4()), "name": name, "size": size},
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

    def cancel(self, cid: str):
        return self.c.delete(f"{API}/uploads/by-client/{cid}")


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


def _cands(env: Env) -> list[sqlite3.Row]:
    with storage._tx(env.db) as db:
        return db.execute(
            "SELECT c.id, c.state, f.current_relpath FROM candidates c"
            " JOIN candidate_files f ON f.candidate_id = c.id"
        ).fetchall()


def _partials(env: Env) -> list[str]:
    return sorted(os.listdir(env.private)) if env.private.exists() else []


def _expire_all(env: Env) -> None:
    """24 h of idle time passed (durable state, no clock patching)."""
    with storage._tx(env.db, write=True) as db:
        db.execute("UPDATE web_uploads SET expires_at = '2000-01-01T00:00:00.000000Z'")


def _two_passes(rig: Rig, *, execute: bool = False) -> datetime:
    """C1 observes, then a stable window later plans (and C2 executes when asked)."""
    t0 = datetime.now(UTC)
    rig.reconcile(t0, execute=execute)
    rig.reconcile(t0 + timedelta(seconds=120), execute=execute)
    return t0


def _half_uploaded(rig: Rig) -> tuple[str, Path]:
    uid = rig.create(6).json()["id"]
    assert rig.patch(uid, 0, b"abc").status_code == 200
    (partial,) = _partials(rig.env)
    return uid, rig.env.private / partial


# --- partials are inert wherever they go ------------------------------------------------


@pytest.mark.parametrize("change", ["moved", "touched", "appended"])
def test_partial_moved_into_incoming_is_never_a_candidate(rig: Rig, change: str):
    _uid, partial = _half_uploaded(rig)
    moved = rig.env.incoming / partial.name
    os.rename(partial, moved)  # what a Finder move keeps: the name
    if change == "touched":
        os.utime(moved, ns=(1, 1))
    elif change == "appended":
        with open(moved, "ab") as f:
            f.write(b"!")
    _two_passes(rig, execute=True)
    assert _cands(rig.env) == []
    assert moved.exists()  # inert, not ours to delete outside the private dir


def test_old_release_discovery_ignores_partials(rig: Rig):
    """`classify_filename` and the `scan_incoming` listing are origin/main's rules (the
    removal hold view is empty here)."""
    _uid, partial = _half_uploaded(rig)
    assert classify_filename(partial.name) is None
    shutil.copy(partial, rig.env.incoming / partial.name)
    shutil.copy(partial, rig.env.incoming / partial.name.lstrip("."))
    result, mount = rig.env.guard().open_verified()
    assert result.ok and mount is not None
    with mount:
        scan = scan_incoming(mount, holds=Holds())
    assert scan.groups == () and scan.ignored_count == 2


def test_kill_mid_upload_then_restart_sweeps_the_stale_partial(rig: Rig):
    uid, _partial = _half_uploaded(rig)
    rig.restart()  # a live session survives a restart and resumes
    assert rig.patch(uid, 3, b"d").json()["offset"] == 4
    # Killed for good: no further client; a day of idle time passes.
    orphan = rig.env.private / f".{'d' * 32}.nmpart"  # crash before its row commit
    orphan.write_bytes(b"x")
    keep = rig.env.private / "notes.txt"  # never ours: only .nmpart names are swept
    keep.write_bytes(b"x")
    _expire_all(rig.env)
    rig.restart()
    assert _partials(rig.env) == ["notes.txt"] and _rows(rig.env) == []
    assert rig.patch(uid, 4, b"ef").json()["code"] == "upload_not_found"
    _two_passes(rig)
    assert _cands(rig.env) == []


def test_restart_resumes_after_a_kill_between_write_and_commit(rig: Rig):
    uid = rig.create(6).json()["id"]
    script = f"""
import os, sys, threading
sys.path.insert(0, {str(TESTS)!r})
from pathlib import Path
from media_upload_env import make_env
from nm_svc_media import uploads
env = make_env(Path({str(rig.env.tmp)!r}), init=False)
u = uploads.UploadAuthority(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
    database=env.db, owner=threading.Lock(), body=threading.Lock())
w = u.chunk({uid!r}, offset=0, length=6)
w.write(b"abcdef")
os.fsync(w._fd)
os._exit(9)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 9, proc.stderr.decode()
    rig.restart()
    assert rig.c.get(f"{API}/uploads/{uid}").json()["offset"] == 0
    assert rig.patch(uid, 0, b"abcdef").json()["offset"] == 6
    assert rig.complete(uid).json()["state"] == "complete"
    assert (rig.env.incoming / NAME).read_bytes() == b"abcdef"


def test_sweep_never_expires_an_upload_while_its_body_is_received(rig: Rig):
    t0 = datetime.now(UTC)
    now = [t0]
    a = uploads.UploadAuthority(
        config_loader=lambda: rig.env.cfg,
        mount_guard_factory=rig.env.guard,
        database=rig.env.db,
        owner=rig.owner,
        body=rig.body,
        now_fn=lambda: now[0],
    )
    cid = str(uuid.uuid4())
    view, _ = a.create(cid, name=NAME, size=6)
    first = a.chunk(view.id, offset=0, length=3)
    first.write(b"abc")
    first.commit()
    first.close(committed=True)
    admitted_at = (
        t0 + uploads.IDLE_EXPIRY - timedelta(seconds=1)
    )  # resumed just in time
    now[0] = admitted_at
    active = a.chunk(view.id, offset=3, length=3)
    try:
        # Admission restarts the idle deadline.
        assert [r["expires_at"] for r in _rows(rig.env)] == [
            uploads._iso(admitted_at + uploads.IDLE_EXPIRY)
        ]
        active.write(b"def")
        # Past even the refreshed deadline while the body still streams: only the held
        # body slot keeps the sweep away.
        now[0] = admitted_at + uploads.IDLE_EXPIRY + timedelta(seconds=1)
        a.sweep()
        try:
            receipt: object = active.commit()
            active.close(committed=True)
        except uploads.UploadError as exc:
            receipt = exc.code
    finally:
        active.close(committed=False)
    assert isinstance(receipt, uploads.UploadView), (
        f"the sweep discarded an admitted upload: {receipt}"
    )
    assert (receipt.id, receipt.offset) == (view.id, 6)
    assert [(rig.env.private / p).read_bytes() for p in _partials(rig.env)] == [
        b"abcdef"
    ]
    again, created = a.create(cid, name=NAME, size=6)
    assert (created, again.id, again.offset) == (False, view.id, 6)
    # Idle control: a day with no PATCH still expires it.
    now[0] += uploads.IDLE_EXPIRY + timedelta(seconds=1)
    a.sweep()
    assert _rows(rig.env) == [] and _partials(rig.env) == []


# --- finalize -------------------------------------------------------------------------


def test_finalize_imports_exactly_once_with_a_jellyfin_link(rig: Rig):
    uid = rig.create(6).json()["id"]
    assert rig.patch(uid, 0, b"abcdef").json()["offset"] == 6
    done = rig.complete(uid)
    assert done.status_code == 200 and done.json()["state"] == "complete"
    assert rig.complete(uid).json()["state"] == "complete"  # idempotent
    assert (rig.env.incoming / NAME).read_bytes() == b"abcdef"
    assert _partials(rig.env) == []
    # Before C1 sees it, the library shows it waiting (no candidate yet).
    page = rig.c.get(f"{API}/library").json()
    assert [(i["state"], i["title"]) for i in page["library"]["items"]] == [
        ("waiting", NAME)
    ]
    t0 = _two_passes(rig, execute=True)
    rig.reconcile(t0 + timedelta(seconds=180), execute=True)
    (cand,) = _cands(rig.env)
    assert cand["state"] == "imported"
    assert rig.c.get(f"{API}/uploads/{uid}").json()["candidate_id"] == cand["id"]
    video = f"{rig.env.root}/{cand['current_relpath']}"
    links.refresh_links(
        rig.env.cfg, _Jellyfin((JellyfinMovieItem(ITEM, video),)), database=rig.env.db
    )
    (item,) = rig.c.get(f"{API}/library").json()["library"]["items"]
    assert (item["id"], item["state"], item["link_state"]) == (
        cand["id"],
        "imported",
        "ready",
    )
    assert item["jellyfin_url"].endswith(f"id={ITEM}")


def _kill_at_rename(rig: Rig, uid: str, *, after: bool) -> None:
    """Run the real `complete` in a child process that exits at the rename boundary:
    just before the rename, or just after it (before the row records the outcome)."""
    script = f"""
import os, sys, threading
sys.path.insert(0, {str(TESTS)!r})
from pathlib import Path
from media_upload_env import make_env
from nm_svc_media import uploads
from nm_svc_media.fs import PosixMediaFilesystem
env = make_env(Path({str(rig.env.tmp)!r}), init=False)
real = PosixMediaFilesystem.rename_exclusive
def boundary(self, *args):
    if {after!r}:
        real(self, *args)
    os._exit(9)
PosixMediaFilesystem.rename_exclusive = boundary
u = uploads.UploadAuthority(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
    database=env.db, owner=threading.Lock(), body=threading.Lock())
u.complete({uid!r})
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 9, proc.stderr.decode()


def _full_upload(rig: Rig) -> tuple[str, str]:
    cid = str(uuid.uuid4())
    uid = rig.create(6, cid=cid).json()["id"]
    assert rig.patch(uid, 0, b"abcdef").json()["offset"] == 6
    return cid, uid


def test_kill_after_rename_then_restart_and_import_never_makes_a_second_copy(rig: Rig):
    cid, uid = _full_upload(rig)
    _kill_at_rename(rig, uid, after=True)
    assert (rig.env.incoming / NAME).read_bytes() == b"abcdef"
    rig.restart()  # startup sweep keeps the in-doubt session
    t0 = _two_passes(rig, execute=True)  # C1/C2 import the published file first
    rig.reconcile(t0 + timedelta(seconds=180), execute=True)
    (cand,) = _cands(rig.env)
    # The browser retries complete, then (as after a lost session) the same UUID.
    done = rig.complete(uid)
    assert done.status_code == 200, done.json()
    assert (done.json()["state"], done.json()["candidate_id"]) == (
        "complete",
        cand["id"],
    )
    again = rig.create(6, cid=cid)
    assert (again.status_code, again.json()["state"]) == (200, "complete")
    assert _partials(rig.env) == []
    _two_passes(rig, execute=True)
    assert [(c["id"], c["state"]) for c in _cands(rig.env)] == [
        (cand["id"], "imported")
    ]


def test_kill_after_rename_with_the_file_gone_is_a_terminal_unknown(rig: Rig):
    cid, uid = _full_upload(rig)
    _kill_at_rename(rig, uid, after=True)
    (rig.env.incoming / NAME).unlink()  # removed before anything saw it
    rig.restart()
    again = rig.create(6, cid=cid)
    assert (again.status_code, again.json()["state"]) == (200, "outcome_unknown")
    assert rig.complete(uid).json()["state"] == "outcome_unknown"
    refused = rig.cancel(cid)  # nothing to cancel that can be proved
    assert (refused.status_code, refused.json()["code"]) == (409, "outcome_unknown")
    assert _partials(rig.env) == [] and _cands(rig.env) == []
    _expire_all(rig.env)
    rig.restart()
    assert rig.create(6, cid=cid).json()["state"] == "outcome_unknown"


@pytest.mark.parametrize("recovery", ["startup", "complete_retry"])
def test_kill_before_rename_redoes_it_once(rig: Rig, recovery: str):
    cid, uid = _full_upload(rig)
    _kill_at_rename(rig, uid, after=False)
    assert not (rig.env.incoming / NAME).exists()
    if recovery == "startup":
        rig.restart()  # the startup sweep redoes the rename
        assert (rig.env.incoming / NAME).read_bytes() == b"abcdef"
    assert rig.complete(uid).json()["state"] == "complete"
    assert (rig.env.incoming / NAME).read_bytes() == b"abcdef"
    assert rig.create(6, cid=cid).json()["state"] == "complete"
    _two_passes(rig)
    assert len(_cands(rig.env)) == 1


def test_c1_in_the_gap_before_the_row_update_gives_one_row_and_the_receipt(rig: Rig):
    _cid, uid = _full_upload(rig)
    real = PosixMediaFilesystem.rename_exclusive

    def then_c1(self, *args):
        real(self, *args)
        rig.reconcile(datetime.now(UTC))  # C1 registers the file before the commit

    with patch.object(PosixMediaFilesystem, "rename_exclusive", then_c1):
        done = rig.complete(uid)
    (cand,) = _cands(rig.env)
    assert done.json()["candidate_id"] == cand["id"]
    items = rig.c.get(f"{API}/library").json()["library"]["items"]
    assert [(i["id"], i["state"]) for i in items] == [(cand["id"], "importing")]


def _sweep_after(rig: Rig, hours: int) -> None:
    uploads.UploadAuthority(
        config_loader=lambda: rig.env.cfg,
        mount_guard_factory=rig.env.guard,
        database=rig.env.db,
        owner=rig.owner,
        body=rig.body,
        now_fn=lambda: datetime.now(UTC) + timedelta(hours=hours),
    ).sweep()


def _incoming(env: Env) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in env.incoming.iterdir()}


def test_name_taken_at_finish_publishes_under_the_next_name_once(rig: Rig):
    (rig.env.incoming / NAME).mkdir()  # a directory at the name, before the finish
    cid, uid = _full_upload(rig)
    done = rig.complete(uid)
    assert done.status_code == 200, "the finish refused a name the collision path owns"
    assert (done.json()["id"], done.json()["state"]) == (uid, "complete")
    _two_passes(rig)
    _sweep_after(rig, 25)
    again = rig.create(6, cid=cid)
    assert (again.status_code, again.json()["id"]) == (200, uid)
    assert again.json()["state"] == "complete"
    assert (rig.env.incoming / NAME).is_dir() and not any(
        (rig.env.incoming / NAME).iterdir()
    )
    files = {p.name: p.read_bytes() for p in rig.env.incoming.iterdir() if p.is_file()}
    assert files == {"Clip (2020) (2).mkv": b"abcdef"}
    assert _partials(rig.env) == []


def test_a_collision_renamed_upload_imports_under_its_original_title(rig: Rig):
    (rig.env.incoming / NAME).mkdir()  # not a movie: only the name is taken
    _, uid = _full_upload(rig)
    assert rig.complete(uid).json()["state"] == "complete"
    (rig.env.incoming / "Clip (2020) (3).mkv").write_bytes(b"other")  # no upload's
    t0 = _two_passes(rig, execute=True)
    rig.reconcile(t0 + timedelta(seconds=180), execute=True)
    sections = rig.c.get(f"{API}/library").json()
    got = {
        (i["title"], i["state"], i["issue"])
        for section in ("library", "review")
        for i in sections[section]["items"]
    }
    assert got == {("Clip", "imported", None), ("Clip (3)", "review", "no_match")}


def test_every_name_taken_at_finish_keeps_the_partial_and_the_fence(rig: Rig):
    taken = {NAME} | {f"Clip (2020) ({n}).mkv" for n in range(2, 101)}
    for name in taken:
        (rig.env.incoming / name).write_bytes(b"unrelated")
    cid, uid = _full_upload(rig)
    done = rig.complete(uid)
    assert done.status_code == 200, "the finish refused a name the collision path owns"
    assert done.json()["state"] == "outcome_unknown"
    _sweep_after(rig, 25)
    again = rig.create(6, cid=cid)
    assert (again.status_code, again.json()["id"]) == (200, uid)
    assert again.json()["state"] == "outcome_unknown"
    assert len(_partials(rig.env)) == 1, "the fully sent file was discarded"
    assert set(_incoming(rig.env)) == taken


def test_name_taken_after_the_intent_publishes_under_the_next_name_once(rig: Rig):
    cid, uid = _full_upload(rig)
    _kill_at_rename(rig, uid, after=False)
    (rig.env.incoming / NAME).write_bytes(b"unrelated")  # someone else's file
    rig.restart()
    _sweep_after(rig, 25)
    again = rig.create(6, cid=cid)
    assert again.status_code == 200, "a publishing UUID was admitted again"
    assert (again.json()["id"], again.json()["state"]) == (uid, "complete")
    assert _incoming(rig.env) == {
        NAME: b"unrelated",
        "Clip (2020) (2).mkv": b"abcdef",
    }
    assert _partials(rig.env) == []
    assert [r["phase"] for r in _rows(rig.env)] == ["complete"]


def test_kill_after_the_collision_rename_recovers_under_the_recorded_name(rig: Rig):
    cid, uid = _full_upload(rig)
    _kill_at_rename(rig, uid, after=False)
    (rig.env.incoming / NAME).write_bytes(b"unrelated")
    _kill_at_rename(
        rig, uid, after=True
    )  # the retry renamed to the next name, then died
    rig.restart()
    assert rig.create(6, cid=cid).json()["state"] == "complete"
    assert _incoming(rig.env) == {
        NAME: b"unrelated",
        "Clip (2020) (2).mkv": b"abcdef",
    }


def test_every_name_taken_after_the_intent_keeps_the_partial_and_the_fence(rig: Rig):
    cid, uid = _full_upload(rig)
    _kill_at_rename(rig, uid, after=False)
    taken = {NAME} | {f"Clip (2020) ({n}).mkv" for n in range(2, 101)}
    for name in taken:
        (rig.env.incoming / name).write_bytes(b"unrelated")
    rig.restart()
    _sweep_after(rig, 25)
    again = rig.create(6, cid=cid)
    assert again.status_code == 200, "a publishing UUID was admitted again"
    assert (again.json()["id"], again.json()["state"]) == (uid, "outcome_unknown")
    assert len(_partials(rig.env)) == 1, "the fully sent file was discarded"
    assert set(_incoming(rig.env)) == taken
    assert set(_incoming(rig.env).values()) == {b"unrelated"}
    assert uploads.COLLISION_NAMES <= 99  # every name it may try was taken


# --- cancel and admission ----------------------------------------------------------------


def test_cancel_before_admission_fences_the_uuid(rig: Rig):
    cid = str(uuid.uuid4())
    assert rig.cancel(cid).status_code == 204  # the POST is still on its way
    late = rig.create(3, cid=cid)
    assert late.status_code == 410 and late.json()["code"] == "upload_canceled"
    assert _partials(rig.env) == []
    assert [r["phase"] for r in _rows(rig.env)] == ["canceled"]


def test_cancel_fence_outlives_restart_and_retention(rig: Rig):
    cid = str(uuid.uuid4())
    assert rig.cancel(cid).status_code == 204  # before its create arrives
    rig.restart()
    later = uploads.UploadAuthority(
        config_loader=lambda: rig.env.cfg,
        mount_guard_factory=rig.env.guard,
        database=rig.env.db,
        owner=rig.owner,
        body=rig.body,
        now_fn=lambda: datetime.now(UTC) + timedelta(hours=25),
    )
    later.sweep()
    late = rig.create(3, cid=cid)
    assert late.status_code == 410 and late.json()["code"] == "upload_canceled"
    assert _partials(rig.env) == []


def test_lost_cancel_reply_retry_is_idempotent(rig: Rig):
    cid = str(uuid.uuid4())
    uid = rig.create(6, cid=cid).json()["id"]
    rig.patch(uid, 0, b"abc")
    assert rig.cancel(cid).status_code == 204  # reply lost: the client retries
    assert rig.cancel(cid).status_code == 204
    assert _partials(rig.env) == []
    assert rig.patch(uid, 3, b"def").json()["code"] == "upload_canceled"
    assert rig.create(6, cid=cid).status_code == 410


def test_cancel_after_complete_is_refused(rig: Rig):
    cid = str(uuid.uuid4())
    uid = rig.create(3, cid=cid).json()["id"]
    rig.patch(uid, 0, b"xyz")
    rig.complete(uid)
    r = rig.cancel(cid)
    assert r.status_code == 409 and r.json()["code"] == "already_complete"


def test_orphan_session_does_not_block_a_new_upload(rig: Rig):
    orphan = rig.create(6).json()["id"]
    rig.patch(orphan, 0, b"abc")  # its tab closed: nobody resumes or cancels it
    second = rig.create(3, name="Other (2021).mkv")
    assert second.status_code == 201
    uid = second.json()["id"]
    assert rig.patch(uid, 0, b"xyz").json()["offset"] == 3
    assert rig.complete(uid).json()["state"] == "complete"
    assert len(_partials(rig.env)) == 1  # only the orphan's, until its expiry


# --- restore -----------------------------------------------------------------------------


def test_restore_discards_upload_rows_and_partials_stay_inert(rig: Rig):
    snap_before = rig.env.tmp / "before.db"
    shutil.copy(rig.env.db, snap_before)
    _uid, _partial = _half_uploaded(rig)  # newer than the snapshot
    done = rig.create(3, name="Done (2019).mkv").json()["id"]
    rig.patch(done, 0, b"xyz")
    snap_mid = rig.env.tmp / "mid.db"
    shutil.copy(rig.env.db, snap_mid)  # holds `done` as receiving
    rig.complete(done)

    rig.close()
    shutil.copy(snap_mid, rig.env.db)  # `done` row restored, its partial is gone
    rig.start()
    assert [r["id"] for r in _rows(rig.env)] == [_uid]
    rig.close()
    shutil.copy(snap_before, rig.env.db)  # no row for the half upload
    rig.start()
    assert _rows(rig.env) == [] and _partials(rig.env) == []
    _two_passes(rig)
    assert [c["current_relpath"] for c in _cands(rig.env)] == [
        "incoming/Done (2019).mkv"
    ]
