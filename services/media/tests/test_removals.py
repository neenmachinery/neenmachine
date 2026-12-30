"""NM-309 PR2: confirmed removal, its crash recovery, holds, and the post-delete refresh.

Real filesystem in a temp dir, real SQLite, real C1/C2 to place items, process kills
via `os._exit` in a child process, and deterministic barriers (no sleeps).
"""

from __future__ import annotations

import io
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_upload_env import HANG_GUARD, TEST_UUID, Env, make_env
from nm_svc_media import app as media_app
from nm_svc_media import links, rebind_cli, removals, restore_cli, storage
from nm_svc_media.app import create_app
from nm_svc_media.fs import PosixMediaFilesystem
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinMovieMatch,
    JellyfinProbeResult,
    JellyfinRefreshResult,
    JellyfinSearchResult,
)
from nm_svc_media.mount import MountCheckResult
from nm_svc_media.outbox import verify_import_destination
from nm_svc_media.reconciler import reconcile_once
from nm_svc_media.removals import Removals, refresh_dirty_library

API = "/media/api"
TESTS = Path(__file__).resolve().parent
T0 = datetime(2026, 1, 1, tzinfo=UTC)
MOVIE = "Movies/Amber Horizon (2001)"


class _Jellyfin(JellyfinClient):
    def __init__(self) -> None:
        super().__init__()
        self.refreshes = 0
        self.on_refresh = None
        self.result = JellyfinRefreshResult(ok=True)

    def search_movies(self, config, *, title, year):
        if title == "Amber Horizon":
            match = JellyfinMovieMatch(
                title=title, year=year, provider_kind="tmdb", provider_id="1"
            )
            return JellyfinSearchResult(ok=True, items=(match,))
        return JellyfinSearchResult(ok=True, items=())

    def refresh_library(self, config):
        self.refreshes += 1
        if self.on_refresh is not None:
            self.on_refresh()
        return self.result


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


@pytest.fixture
def lock() -> threading.Lock:
    return threading.Lock()


def _reconcile(env: Env, lock, now=T0, **kw):
    return reconcile_once(
        config_loader=lambda: env.cfg,
        mount_guard_factory=env.guard,
        jellyfin_client=_Jellyfin(),
        database=env.db,
        now_fn=lambda: now,
        deliver_outboxes=False,
        lock=lock,
        **kw,
    )


def _place(env: Env, lock) -> tuple[str, str]:
    """Run real C1 + C2: one imported movie (video + subtitle) and one review clip."""
    (env.incoming / "Amber.Horizon.2001.mkv").write_bytes(b"v" * 4096)
    (env.incoming / "Amber.Horizon.2001.en.srt").write_bytes(b"subtitle")
    (env.incoming / "mystery_clip.mkv").write_bytes(b"m" * 2048)
    _reconcile(env, lock, T0)
    summary = _reconcile(env, lock, T0 + timedelta(seconds=61))
    assert summary.imported == 1 and summary.review_placed == 1
    with storage._tx(env.db) as db:
        rows = {
            r["state"]: r["id"]
            for r in db.execute("SELECT id, state FROM candidates").fetchall()
        }
    return rows["imported"], rows["review"]


def _version(env: Env, cid: str) -> int:
    return storage.get_candidate_detail(cid, database=env.db).candidate.version


def _app(env: Env, lock):
    return create_app(
        config_loader=lambda: env.cfg,
        mount_checker=lambda _c: MountCheckResult(ok=True, layout_verified=True),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable"),
        database=env.db,
        enable_scheduler=False,
        mount_guard_factory=env.guard,
        reconcile_lock=lock,
        upload_owner=threading.Lock(),
    )


@pytest.fixture
def client(env: Env, lock):
    with TestClient(_app(env, lock)) as c:
        yield c


def _delete(client, cid: str, version: int | str | None):
    headers = {} if version is None else {"if-match": f'"{version}"'}
    return client.delete(f"{API}/candidates/{cid}", headers=headers)


def _remover(env: Env, lock, fs=None) -> Removals:
    return Removals(
        config_loader=lambda: env.cfg,
        mount_guard_factory=env.guard,
        database=env.db,
        reconcile=lock,
        fs=fs,
    )


def _rows(env: Env, table: str) -> list:
    with storage._tx(env.db) as db:
        return db.execute(f"SELECT * FROM {table}").fetchall()


def _private(env: Env) -> Path:
    return env.root / ".staging" / removals.PRIVATE_DIR


def _gone(env: Env, cid: str) -> bool:
    with storage._tx(env.db) as db:
        return (
            db.execute(
                "SELECT 1 FROM candidates WHERE id = ? UNION ALL "
                "SELECT 1 FROM media_removals WHERE candidate_id = ? UNION ALL "
                "SELECT 1 FROM imports WHERE candidate_id = ?",
                (cid, cid, cid),
            ).fetchone()
            is None
        )


def _dirty(env: Env):
    rows = _rows(env, "library_dirty")
    return None if not rows else (rows[0]["generation"], rows[0]["pending"])


# --- delete writes ---------------------------------------------------------------


def test_remove_imported_and_review_groups(client, env, lock):
    movie, clip = _place(env, lock)
    lib = client.get(f"{API}/library").json()
    assert {r["id"]: r["can_remove"] for r in lib["library"]["items"]} == {movie: True}
    assert {r["id"]: r["can_remove"] for r in lib["review"]["items"]} == {clip: True}

    assert _delete(client, movie, _version(env, movie)).status_code == 204
    assert not (env.root / MOVIE).exists()
    assert _gone(env, movie) and _rows(env, "delivery_outbox") == []
    assert _dirty(env) == (1, 1)
    assert os.listdir(_private(env)) == []

    assert _delete(client, clip, _version(env, clip)).status_code == 204
    assert not (env.root / "review" / clip).exists() and _gone(env, clip)
    assert _dirty(env) == (1, 1)  # review removal never marks the library dirty
    # Already absent: the same request again is a success, ids are never reused.
    assert _delete(client, clip, 1).status_code == 204


def test_delete_refusals_change_nothing(client, env, lock):
    movie, _clip = _place(env, lock)
    v = _version(env, movie)
    assert _delete(client, movie, None).status_code == 428
    for bad in ('W/"3"', "3", '"03"', '"x"'):
        r = client.delete(f"{API}/candidates/{movie}", headers={"if-match": bad})
        assert r.status_code == 400, bad
    assert _delete(client, "NOT-AN-ID", v).status_code == 400
    r = _delete(client, movie, v + 1)
    assert (r.status_code, r.json()["code"]) == (409, "version_conflict")
    r = client.request(
        "DELETE",
        f"{API}/candidates/{movie}",
        headers={"if-match": f'"{v}"'},
        content=b"x",
    )
    assert r.status_code in (400, 413)
    # Loose incoming input is never removable.
    (env.incoming / "Loose.Film.1999.mkv").write_bytes(b"l")
    _reconcile(env, lock, T0 + timedelta(seconds=120))
    loose = next(r["id"] for r in _rows(env, "candidates") if r["state"] == "observing")
    r = _delete(client, loose, _version(env, loose))
    assert (r.status_code, r.json()["code"]) == (409, "item_busy")
    assert (env.root / MOVIE).is_dir() and _rows(env, "media_removals") == []


def _swap_same_bytes(path: Path, aside: Path) -> None:
    data = path.read_bytes()
    st = path.stat()
    # Keep the old inode alive (moved aside on the same volume): ext4 reuses a freed
    # inode number at once, which would make the copy look like the original.
    os.rename(path, aside)
    path.write_bytes(data)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


@pytest.mark.parametrize(
    "mutate",
    [
        "extra",
        "nested",
        "hardlink",
        "symlink_member",
        "content",
        "substituted_inode",
        "leaf_symlink",
    ],
)
def test_foreign_or_substituted_bytes_are_kept(client, env, lock, tmp_path, mutate):
    movie, _clip = _place(env, lock)
    folder = env.root / MOVIE
    video = folder / "Amber Horizon (2001).mkv"
    if mutate == "extra":
        (folder / ".DS_Store").write_bytes(b"finder")
    elif mutate == "nested":
        (folder / "extras").mkdir()
    elif mutate == "hardlink":
        os.link(video, env.root / "Movies" / "alias.mkv")
    elif mutate == "symlink_member":
        sub = folder / "Amber Horizon (2001).en.srt"
        sub.unlink()
        sub.symlink_to(video)
    elif mutate == "content":
        st = video.stat()
        with video.open("r+b") as f:
            f.write(b"X")
        os.utime(video, ns=(st.st_atime_ns, st.st_mtime_ns))
    elif mutate == "substituted_inode":
        _swap_same_bytes(video, env.root.parent / "aside")
    elif mutate == "leaf_symlink":
        elsewhere = tmp_path / "elsewhere"
        shutil.move(str(folder), elsewhere)
        folder.symlink_to(elsewhere, target_is_directory=True)
    before = sorted(p.name for p in (env.root / "Movies").rglob("*"))
    r = _delete(client, movie, _version(env, movie))
    assert (r.status_code, r.json()["code"]) == (409, "media_changed")
    assert sorted(p.name for p in (env.root / "Movies").rglob("*")) == before
    assert _rows(env, "media_removals") == [] and not _gone(env, movie)


# --- crash points (process kill) and replay -----------------------------------------


def _killed(env: Env, cid: str, version: int, patch: str) -> None:
    script = f"""
import os, sys, threading
sys.path.insert(0, {str(TESTS)!r})
from pathlib import Path
from media_upload_env import make_env
from nm_svc_media import removals
from nm_svc_media.fs import PosixMediaFilesystem
env = make_env(Path({str(env.tmp)!r}), init=False)
{patch}
lock = threading.Lock()
r = removals.Removals(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
                      database=env.db, reconcile=lock)
r.remove({cid!r}, {version})
os._exit(9)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 9, proc.stderr.decode()


def _intent(env: Env):
    (row,) = _rows(env, "media_removals")
    return row


KILL_BEFORE_MOVE = "PosixMediaFilesystem.rename_exclusive = lambda *a, **k: os._exit(9)"
KILL_AFTER_MOVE = "removals.Removals._commit_captured = lambda self, i: os._exit(9)"
KILL_AFTER_UNLINK = """
_unlink = os.unlink
def _one(*a, **k):
    _unlink(*a, **k)
    os._exit(9)
os.unlink = _one
"""
KILL_BEFORE_COMMIT = "removals.Removals._commit_removed = lambda self, i: os._exit(9)"


@pytest.mark.parametrize(
    ("patch", "phase"),
    [
        (KILL_BEFORE_MOVE, "claimed"),
        (KILL_AFTER_MOVE, "claimed"),
        (KILL_AFTER_UNLINK, "captured"),
        (KILL_BEFORE_COMMIT, "captured"),
    ],
)
def test_kill_at_each_step_then_restart_finishes_exactly_once(env, lock, patch, phase):
    movie, _clip = _place(env, lock)
    _killed(env, movie, _version(env, movie), patch)
    assert _intent(env)["phase"] == phase and not _gone(env, movie)
    # The restarted reconcile pass replays the intent before C2 and C1.
    _reconcile(env, lock, T0 + timedelta(seconds=200))
    assert _gone(env, movie) and not (env.root / MOVIE).exists()
    assert os.listdir(_private(env)) == [] and _dirty(env) == (1, 1)


@pytest.mark.parametrize(
    "edit",
    [
        "UPDATE media_removal_members SET ino = 'i' || ino",
        "UPDATE media_removal_members SET dev = dev + 0.5",
        "UPDATE media_removal_members SET size = -1",
        "UPDATE media_removal_members SET name = 'a/b' WHERE ordinal = 0",
        "UPDATE media_removal_members SET sha256 = 'x'",
        "UPDATE media_removals SET dir_ino = 'd'",
    ],
)
def test_corrupt_removal_rows_are_refused_and_fail_closed(env, lock, edit):
    """The schema refuses a wrong-typed member or intent field. Written anyway (CHECK
    constraints off), the live reader refuses it: replay deletes nothing, the hold
    view is unavailable, and the captured bytes stay in the slot."""
    movie, _clip = _place(env, lock)
    _killed(env, movie, _version(env, movie), KILL_AFTER_MOVE)
    with closing(sqlite3.connect(env.db)) as db:
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute(edit)
        with db:
            db.execute("PRAGMA ignore_check_constraints = ON")
            assert db.execute(edit).rowcount > 0
    (slot,) = list(_private(env).iterdir())
    before = sorted(p.name for p in slot.iterdir())
    assert removals.read_holds(database=env.db) is None
    _reconcile(env, lock, T0 + timedelta(seconds=200))
    assert sorted(p.name for p in slot.iterdir()) == before and not _gone(env, movie)


def _refrozen_without_video(db: sqlite3.Connection) -> None:
    """Lose the video member row, then refreeze the intent's count and digest over
    what is left: only the candidate's settled files still show the full roster."""
    db.execute("DELETE FROM media_removal_members WHERE name LIKE '%.mkv'")
    ((published, leaf),) = db.execute(
        "SELECT published, source_leaf FROM media_removals"
    ).fetchall()
    members = [
        removals.Member(*r)
        for r in db.execute(
            "SELECT name, dev, ino, size, mtime_ns, sha256 FROM media_removal_members"
        )
    ]
    parent = "Movies" if published else "review"
    db.execute(
        "UPDATE media_removals SET member_count = ?, roster_sha256 = ?",
        (len(members), removals.roster_digest(parent, leaf, members)),
    )


# SQLite-valid edits (no CHECK is broken) that leave two rosters disagreeing.
ROSTER_EDITS = {
    "no_members": "DELETE FROM media_removal_members",
    "lost_video_member": "DELETE FROM media_removal_members WHERE name LIKE '%.mkv'",
    "lost_subtitle_member": (
        "DELETE FROM media_removal_members WHERE name LIKE '%.srt'"
    ),
    "count_tamper": "UPDATE media_removals SET member_count = member_count + 1",
    "digest_tamper": f"UPDATE media_removals SET roster_sha256 = '{'0' * 64}'",
    "lost_candidate_file": (
        "DELETE FROM candidate_files WHERE current_relpath LIKE '%.srt'"
    ),
    "refrozen_without_video": _refrozen_without_video,
    # The candidate no longer records the settled roster the intent froze.
    "member_not_captured": (
        "UPDATE candidate_files SET capture_phase = 'source'"
        " WHERE current_relpath LIKE '%.mkv'"
    ),
    "candidate_not_settled": "UPDATE candidates SET state = 'staging'",
}


def _edit(db: sqlite3.Connection, edit) -> None:
    if callable(edit):
        edit(db)
    else:
        assert db.execute(edit).rowcount > 0


@pytest.mark.parametrize("edit", ROSTER_EDITS.values(), ids=ROSTER_EDITS.keys())
def test_a_removal_roster_that_disagrees_fails_closed(env, lock, edit):
    """One roster: the member rows must match the count and digest the intent froze
    at claim and the candidate's settled files. A lost or changed row on either side
    makes the hold view unavailable: replay deletes nothing, bytes stay in the slot."""
    movie, _clip = _place(env, lock)
    _killed(env, movie, _version(env, movie), KILL_AFTER_MOVE)
    assert removals.read_holds(database=env.db) is not None
    with closing(sqlite3.connect(env.db)) as db, db:
        _edit(db, edit)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    (slot,) = list(_private(env).iterdir())
    before = sorted(p.name for p in slot.iterdir())
    assert removals.read_holds(database=env.db) is None
    _reconcile(env, lock, T0 + timedelta(seconds=200))
    assert sorted(p.name for p in slot.iterdir()) == before
    assert _rows(env, "media_removals") != []


def test_kill_after_commit_before_response_then_same_request_is_204(client, env, lock):
    movie, _clip = _place(env, lock)
    v = _version(env, movie)
    _killed(env, movie, v, "")
    assert _gone(env, movie)
    assert _delete(client, movie, v).status_code == 204


def test_moved_slot_commits_even_when_a_replacement_takes_the_old_name(
    client, env, lock
):
    movie, _clip = _place(env, lock)
    v = _version(env, movie)
    _killed(env, movie, v, KILL_AFTER_MOVE)
    replacement = env.root / MOVIE
    replacement.mkdir()
    (replacement / "Amber Horizon (2001).mkv").write_bytes(b"new bytes")
    # The same confirmed version settles its own intent; a different one never does.
    assert _delete(client, movie, v + 1).json()["code"] == "version_conflict"
    assert _delete(client, movie, v).status_code == 204
    assert (replacement / "Amber Horizon (2001).mkv").read_bytes() == b"new bytes"


def test_changed_slot_goes_back_and_hold_blocks_every_pass(client, env, lock):
    movie, clip = _place(env, lock)
    v = _version(env, clip)
    _killed(env, clip, v, KILL_AFTER_MOVE)
    slot = _private(env) / _intent(env)["slot"]
    (slot / "foreign.txt").write_bytes(b"keep me")
    _reconcile(env, lock, T0 + timedelta(seconds=200))
    # Put back with no-replace, kept as a permanent conflict, row still review.
    assert (env.root / "review" / clip / "foreign.txt").read_bytes() == b"keep me"
    assert _intent(env)["conflict"] == 1
    assert storage.get_candidate_detail(clip, database=env.db).candidate.state == (
        "review"
    )
    row = next(
        r
        for r in client.get(f"{API}/library").json()["review"]["items"]
        if r["id"] == clip
    )
    assert (row["issue"], row["can_remove"], row["can_manual_import"]) == (
        "media_changed",
        False,
        False,
    )
    r = _delete(client, clip, v)
    assert (r.status_code, r.json()["code"]) == (409, "media_changed")
    r = client.post(
        f"{API}/candidates/{clip}/import",
        json={"expected_version": v, "title": "Mystery", "year": 2000},
    )
    assert (r.status_code, r.json()["code"]) == (409, "item_busy")
    # The hold view: the removal's members are in it.
    held = storage.get_candidate_detail(clip, database=env.db).candidate.files
    assert removals.read_holds(database=env.db).covers(held)
    # Imported hold: C3 deliveries and the link job skip it.
    assert len(storage.list_pending_outbox_items(database=env.db)) == 2
    with storage._tx(env.db, write=True) as db:
        db.execute(
            "INSERT INTO media_removals SELECT ?, ?, phase, 1, ?, 1, volume_dev,"
            " private_ino, parent_ino, 'x', dir_ino, member_count, roster_sha256,"
            " created_at, updated_at"
            " FROM media_removals",
            (movie, "f" * 32, _version(env, movie)),
        )
    assert storage.list_pending_outbox_items(database=env.db) == ()
    jf = _Jellyfin()
    assert links.refresh_links(env.cfg, jf, database=env.db).checked == 0


def test_rename_race_moving_a_wrong_object_restores_it(client, env, lock, tmp_path):
    movie, _clip = _place(env, lock)
    folder = env.root / MOVIE
    aside = env.root / "Movies" / "aside"

    class Racing(PosixMediaFilesystem):
        def rename_exclusive(self, src_fd, src, dst_fd, dst):
            if src == folder.name and not aside.exists():
                folder.rename(aside)  # the owned dir leaves just before the rename
                folder.mkdir()
                (folder / "theirs.mkv").write_bytes(b"theirs")
            super().rename_exclusive(src_fd, src, dst_fd, dst)

    with pytest.raises(removals.MediaError) as exc:
        _remover(env, lock, Racing()).remove(movie, _version(env, movie))
    assert exc.value.code == "media_changed"
    assert (folder / "theirs.mkv").read_bytes() == b"theirs"
    assert sorted(os.listdir(aside)) == [
        "Amber Horizon (2001).en.srt",
        "Amber Horizon (2001).mkv",
    ]
    assert _intent(env)["conflict"] == 1 and os.listdir(_private(env)) == []


def test_wrong_volume_or_missing_paths_never_delete(client, env, lock):
    movie, _clip = _place(env, lock)
    _killed(env, movie, _version(env, movie), KILL_BEFORE_MOVE)
    with storage._tx(env.db, write=True) as db:
        db.execute("UPDATE media_removals SET volume_dev = volume_dev + 1")
    _reconcile(env, lock, T0 + timedelta(seconds=200))
    assert (env.root / MOVIE).is_dir() and _intent(env)["conflict"] == 0
    with storage._tx(env.db, write=True) as db:
        db.execute("UPDATE media_removals SET volume_dev = volume_dev - 1")
    # Unmounted: nothing replays, the hold stays.
    shutil.move(str(env.root), str(env.tmp / "unplugged"))
    _reconcile(env, lock, T0 + timedelta(seconds=300))
    assert (env.tmp / "unplugged" / MOVIE).is_dir() and not _gone(env, movie)


# --- concurrency -------------------------------------------------------------------


def test_second_delete_and_manual_queue_wait_out_a_running_removal(
    client, env, lock, monkeypatch
):
    monkeypatch.setattr(removals, "GATE_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(media_app, "_GATE_WAIT_SECONDS", 0.05)
    movie, clip = _place(env, lock)
    hashing, release = threading.Event(), threading.Event()

    class Slow(PosixMediaFilesystem):
        def verify_regular_file(self, *a, **k):
            hashing.set()
            assert release.wait(HANG_GUARD)
            return super().verify_regular_file(*a, **k)

    first = threading.Thread(
        target=_remover(env, lock, Slow()).remove,
        args=(movie, _version(env, movie)),
    )
    first.start()
    try:
        assert hashing.wait(HANG_GUARD)
        r = _delete(client, movie, _version(env, movie))
        assert (r.status_code, r.json()["code"]) == (409, "item_busy")
        r = client.post(
            f"{API}/candidates/{clip}/import",
            json={"expected_version": _version(env, clip), "title": "M", "year": 2000},
        )
        assert (r.status_code, r.json()["code"]) == (409, "item_busy")
        # Reads stay responsive while the removal hashes under the lock.
        assert client.get(f"{API}/library").status_code == 200
    finally:
        release.set()
        first.join(HANG_GUARD)
    assert _gone(env, movie)


# --- post-delete refresh -----------------------------------------------------------


def test_dirty_refresh_retries_and_keeps_a_newer_generation(client, env, lock):
    movie, clip = _place(env, lock)
    assert _delete(client, movie, _version(env, movie)).status_code == 204
    jf = _Jellyfin()
    jf.result = JellyfinRefreshResult(ok=False, reason="jellyfin_http_error")
    now = datetime.now(UTC) + timedelta(seconds=1)
    out = refresh_dirty_library(
        env.cfg, jf, mount_guard_factory=env.guard, database=env.db, now=now
    )
    assert (out.sent, out.error) == (False, "jellyfin_http_error")
    (row,) = _rows(env, "library_dirty")
    assert row["pending"] == 1 and row["attempts"] == 1
    # Not due yet: no send. A later tick (or a restarted process) retries.
    out = refresh_dirty_library(
        env.cfg, jf, mount_guard_factory=env.guard, database=env.db, now=now
    )
    assert not out.sent and jf.refreshes == 1
    later = now + timedelta(hours=2)
    jf.result = JellyfinRefreshResult(ok=True)

    def second_delete_during_send():
        with storage._tx(env.db, write=True) as db:
            removals.mark_library_dirty(db, "2026-01-01T00:00:00.000000Z")

    jf.on_refresh = second_delete_during_send
    out = refresh_dirty_library(
        env.cfg, jf, mount_guard_factory=env.guard, database=env.db, now=later
    )
    assert out.sent and _dirty(env) == (2, 1)
    jf.on_refresh = None
    refresh_dirty_library(
        env.cfg, jf, mount_guard_factory=env.guard, database=env.db, now=later
    )
    assert _dirty(env) == (2, 0) and jf.refreshes == 3
    # Never import or timeline work for a delete; a review removal sends nothing.
    assert _rows(env, "imports") == [] and _rows(env, "delivery_outbox") == []
    assert _delete(client, clip, _version(env, clip)).status_code == 204
    refresh_dirty_library(
        env.cfg, jf, mount_guard_factory=env.guard, database=env.db, now=later
    )
    assert jf.refreshes == 3


def test_dirty_refresh_waits_for_the_verified_volume(client, env, lock):
    movie, _clip = _place(env, lock)
    assert _delete(client, movie, _version(env, movie)).status_code == 204
    shutil.move(str(env.root), str(env.tmp / "unplugged"))
    jf = _Jellyfin()
    out = refresh_dirty_library(
        env.cfg,
        jf,
        mount_guard_factory=env.guard,
        database=env.db,
        now=datetime.now(UTC) + timedelta(seconds=1),
    )
    assert out.error == "destination_mount_unavailable" and jf.refreshes == 0
    assert _dirty(env) == (1, 1)


# --- offline drive move: verified rebind ------------------------------------------


def _moved(env: Env, lock, tmp_path: Path):
    movie, clip = _place(env, lock)
    (tmp_path / "new").mkdir()
    new = make_env(tmp_path / "new")
    for part in ("Movies", "review"):
        shutil.rmtree(new.root / part)
        shutil.copytree(env.root / part, new.root / part, copy_function=shutil.copy2)

    def factory(cfg):
        return env.guard(cfg) if str(cfg.root) == str(env.root) else new.guard(cfg)

    def run(*args: str) -> tuple[int, str]:
        out = io.StringIO()
        code = rebind_cli.run_cli(
            ["--database", str(env.db), *args],
            config_loader=lambda: new.cfg,
            guard_factory=factory,
            stdout=out,
        )
        return code, out.getvalue()

    return movie, clip, new, run


def test_rebind_proves_copies_then_c3_and_removal_work_on_the_new_drive(
    env, lock, tmp_path
):
    movie, clip, new, run = _moved(env, lock, tmp_path)
    src = ["--source-root", str(env.root), "--source-volume-uuid", TEST_UUID]
    pending = storage.list_pending_outbox_items(database=env.db)[0]
    assert not verify_import_destination(
        new.cfg, pending, mount_guard_factory=new.guard
    ).ok
    code, out = run(*src)
    assert code == 1 and "verified copies to rebind: 2" in out
    v_before = _version(env, movie)
    assert run(*src, "--apply")[0] == 0
    assert _version(env, movie) == v_before + 1
    assert run(*src)[0] == 0  # idempotent: already bound
    pending = storage.list_pending_outbox_items(database=env.db)[0]
    assert verify_import_destination(new.cfg, pending, mount_guard_factory=new.guard).ok
    # The old copy stays; removal on the new drive deletes only the new copy.
    remover = Removals(
        config_loader=lambda: new.cfg,
        mount_guard_factory=new.guard,
        database=env.db,
        reconcile=lock,
    )
    remover.remove(movie, _version(env, movie))
    remover.remove(clip, _version(env, clip))
    assert not (new.root / MOVIE).exists() and (env.root / MOVIE).is_dir()
    assert not (new.root / "review" / clip).exists()


def test_rebind_refuses_changed_copies_and_unsettled_work(env, lock, tmp_path):
    movie, _clip, new, run = _moved(env, lock, tmp_path)
    copy = new.root / MOVIE / "Amber Horizon (2001).mkv"
    copy.write_bytes(b"x" * 4096)
    code, out = run("--trust-recorded-hashes", "--apply")
    assert code == 2 and "unresolved groups: 1" in out
    with storage._tx(env.db) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM candidate_files WHERE source_ino = ?",
                (copy.stat().st_ino,),
            ).fetchone()[0]
            == 0
        )
    copy.unlink()
    shutil.copy2(env.root / MOVIE / copy.name, copy)
    assert run("--trust-recorded-hashes", "--apply")[0] == 0
    with storage._tx(env.db, write=True) as db:  # an unsettled removal intent
        db.execute(
            "INSERT INTO media_removals VALUES (?, ?, 'claimed', 0, 1, 1, 1, 1, 1,"
            " 'x', 1, 1, ?, 'now', 'now')",
            (movie, "e" * 32, "0" * 64),
        )
    assert run("--trust-recorded-hashes")[0] == 2


# --- DB-only restore: no replay of removal authority --------------------------------


def _install(env: Env, working: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(f"{env.db}{suffix}").unlink(missing_ok=True)
    shutil.copy2(working, env.db)


def test_restore_strips_removal_intents_and_keeps_slot_bytes(env, lock, tmp_path):
    movie, _clip = _place(env, lock)
    before = tmp_path / "before.db"
    shutil.copy2(env.db, before)  # a backup older than the removal
    _killed(env, movie, _version(env, movie), KILL_AFTER_MOVE)
    (slot,) = os.listdir(_private(env))
    kept = {p.name: p.read_bytes() for p in (_private(env) / slot).iterdir()}
    during = tmp_path / "during.db"
    with (
        closing(sqlite3.connect(env.db)) as src,
        closing(sqlite3.connect(during)) as dst,
    ):
        src.backup(dst)  # a backup that holds the claimed intent

    def restore(working: Path, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        code = restore_cli.run_cli(
            ["--working", str(working), "--current", str(env.db), *args],
            config_loader=lambda: env.cfg,
            guard_factory=env.guard,
            stdout=out,
        )
        return code, out.getvalue()

    # The movie's library row has no files left in `Movies/`: only the explicit
    # metadata-only drop lets either backup go in.
    code, out = restore(before)
    assert code == 2 and "removal slots kept: 1" in out
    assert "settled groups missing from the tree: 1" in out
    code, out = restore(during, "--drop-missing-library-rows")
    assert code == 1 and "removal intents to strip: 1" in out
    assert restore(during, "--apply", "--drop-missing-library-rows")[0] == 0
    _install(env, during)
    assert _rows(env, "media_removals") == [] and _dirty(env)[1] == 1
    _reconcile(env, lock, T0 + timedelta(seconds=200))
    # Nothing replays against the slot: its bytes stay.
    assert {p.name: p.read_bytes() for p in (_private(env) / slot).iterdir()} == kept


def test_restore_refuses_then_retires_unfinished_imports_without_touching_bytes(
    env, lock, tmp_path
):
    _movie, clip = _place(env, lock)
    storage.queue_review_import(
        clip,
        expected_version=_version(env, clip),
        title="Mystery",
        year=2001,
        database=env.db,
    )
    review = env.root / "review" / clip
    before = {p.name: p.read_bytes() for p in review.iterdir()}
    working = tmp_path / "working.db"
    with (
        closing(sqlite3.connect(env.db)) as src,
        closing(sqlite3.connect(working)) as dst,
    ):
        src.backup(dst)  # a backup with a queued C2 plan
    os.rename(env.root / MOVIE / "Amber Horizon (2001).en.srt", tmp_path / "aside")

    def restore(*args: str) -> tuple[int, str]:
        out = io.StringIO()
        code = restore_cli.run_cli(
            ["--working", str(working), "--current", str(env.db), *args],
            config_loader=lambda: env.cfg,
            guard_factory=env.guard,
            stdout=out,
        )
        return code, out.getvalue()

    code, out = restore("--apply")
    assert code == 2 and "unfinished imports in backup: 1" in out
    assert "settled files not matching the tree: 1" in out
    # A group missing one file is never dropped: it waits for an offline fix.
    flags = ("--apply", "--retire-unsettled-imports", "--drop-missing-library-rows")
    assert restore(*flags)[0] == 2
    os.rename(tmp_path / "aside", env.root / MOVIE / "Amber Horizon (2001).en.srt")
    assert restore(*flags)[0] == 0
    _install(env, working)
    with storage._tx(env.db) as db:
        assert (
            db.execute("SELECT state FROM candidates WHERE id = ?", (clip,)).fetchone()[
                0
            ]
            == "conflict"
        )
    # The next pass runs C2 for real: the retired plan never moves a byte.
    _reconcile(env, lock, T0 + timedelta(seconds=300))
    assert {p.name: p.read_bytes() for p in review.iterdir()} == before
    assert not any((env.root / "Movies").glob("Mystery*"))


class _Interrupt(Exception):
    pass


def _stop_after_first_capture(step, _cid, _detail):
    if step == "after_capture_member_commit":
        raise _Interrupt


STEM = "Amber.Horizon.2001"
VIDEO = f"{STEM}.mkv"
DROP = "Other.Film.1999.mkv"
RENAMED = "zz-renamed.mkv"
FRAGMENT = "Moved fragment (2019).mkv"
DROP_ROWS = "--drop-missing-library-rows"
QUARANTINE = "--quarantine-unresolved"


def _backup(env: Env, tmp: Path) -> None:
    with (
        closing(sqlite3.connect(env.db)) as src,
        closing(sqlite3.connect(tmp / "working.db")) as dst,
    ):
        src.backup(dst)


def _c2(change):
    """The backup predates the whole C2 group; C2 stopped after capturing the
    subtitle, leaving the video in `incoming/`; then `change` runs."""

    def setup(env: Env, lock, tmp: Path) -> set[str]:
        (env.incoming / VIDEO).write_bytes(b"v" * 4096)
        (env.incoming / f"{STEM}.en.srt").write_bytes(b"subtitle")
        _backup(env, tmp)  # before C1 saw the drop
        _reconcile(env, lock, T0)
        with pytest.raises(_Interrupt):
            _reconcile(
                env,
                lock,
                T0 + timedelta(seconds=61),
                on_transition=_stop_after_first_capture,
            )
        assert [p.name for p in env.incoming.iterdir()] == [VIDEO]
        change(env, tmp)
        return set()

    return setup


def _replace_same_name(env: Env, tmp: Path) -> None:
    replacement = tmp / "replacement.mkv"
    replacement.write_bytes((env.incoming / VIDEO).read_bytes())
    replacement.replace(env.incoming / VIDEO)  # atomic, same bytes, new inode


def _replace_case_alias(env: Env, tmp: Path) -> None:
    replacement = tmp / "replacement.mkv"
    replacement.write_bytes((env.incoming / VIDEO).read_bytes())
    (env.incoming / VIDEO).unlink()
    replacement.replace(env.incoming / VIDEO.lower())


def _member_at_other_path(env: Env, _tmp: Path) -> None:
    (staged,) = [p for p in (env.root / ".staging").rglob("*.srt") if p.is_file()]
    staged.replace(env.incoming / VIDEO)  # the captured subtitle, at the video's path


def _member_renamed(env: Env, _tmp: Path) -> None:
    os.rename(env.incoming / VIDEO, env.incoming / RENAMED)


def _unrelated_drop(env: Env, _tmp: Path) -> None:
    (env.incoming / DROP).write_bytes(b"d" * 512)


def _reused_name_two_generations(env: Env, tmp: Path) -> None:
    """The backup records the video (inode A) of the interrupted import; that import
    then finishes, and a later drop reuses the names and is interrupted the same way,
    so the current DB records the video's path with inode B."""
    _backup(env, tmp)
    first = (env.incoming / VIDEO).stat().st_ino
    lock = threading.Lock()
    _reconcile(env, lock, T0 + timedelta(seconds=122))
    assert list(env.incoming.iterdir()) == []
    (env.incoming / VIDEO).write_bytes(b"v" * 4096)
    (env.incoming / f"{STEM}.en.srt").write_bytes(b"second subtitle")
    _reconcile(env, lock, T0 + timedelta(seconds=183))
    with pytest.raises(_Interrupt):
        _reconcile(
            env,
            lock,
            T0 + timedelta(seconds=244),
            on_transition=_stop_after_first_capture,
        )
    assert [p.name for p in env.incoming.iterdir()] == [VIDEO]
    assert (env.incoming / VIDEO).stat().st_ino != first


def _no_unfinished_groups(env: Env, _lock, tmp: Path) -> set[str]:
    _backup(env, tmp)
    _unrelated_drop(env, tmp)
    return set()


def _removal_fragment_in_intake(env: Env, lock, tmp: Path) -> set[str]:
    """The backup predates a removal that was killed after it moved the movie into its
    capture slot; then the captured video is moved back into intake under a new name.
    The current DB's removal hold still covers that inode."""
    movie, _clip = _place(env, lock)
    _backup(env, tmp)
    _killed(env, movie, _version(env, movie), KILL_AFTER_MOVE)
    (slot,) = list(_private(env).iterdir())
    (video,) = slot.glob("*.mkv")
    video.rename(env.incoming / FRAGMENT)
    return {movie}


def _stale_row_after_removal(env: Env, lock, tmp: Path) -> set[str]:
    """The backup predates a removal that completed: its library row has no files."""
    movie, _clip = _place(env, lock)
    _backup(env, tmp)
    _remover(env, lock).remove(movie, _version(env, movie))
    assert _gone(env, movie) and not (env.root / MOVIE).exists()
    return {movie}


def _escaping_settled_path(env: Env, lock, tmp: Path) -> set[str]:
    """A settled row's path climbs out of `Movies/` to a file with its identity."""
    movie, _clip = _place(env, lock)
    _backup(env, tmp)
    outside = env.root / "x"
    outside.write_bytes(b"subtitle")
    st = outside.stat()
    with closing(sqlite3.connect(tmp / "working.db")) as db, db:
        db.execute(
            "UPDATE candidate_files SET current_relpath = 'Movies/../x',"
            " source_dev = ?, source_ino = ? WHERE candidate_id = ?"
            " AND current_relpath LIKE '%.srt'",
            (st.st_dev, st.st_ino, movie),
        )
    return set()


def _malformed_removal(edit):
    """The backup predates the movie; a removal of it was killed after the capture
    move and the captured video was moved back into intake. Then the current DB's
    removal rows are corrupted by `edit` (SQL or a callable), run with CHECK
    constraints off (a raw write the schema would refuse, or a SQLite-valid edit that
    leaves two rosters disagreeing): they no longer prove which inodes it holds."""

    def setup(env: Env, lock, tmp: Path) -> set[str]:
        _backup(env, tmp)
        movie, _clip = _place(env, lock)
        _killed(env, movie, _version(env, movie), KILL_AFTER_MOVE)
        (slot,) = list(_private(env).iterdir())
        (video,) = slot.glob("*.mkv")
        video.rename(env.incoming / FRAGMENT)
        with closing(sqlite3.connect(env.db)) as db, db:
            db.execute("PRAGMA ignore_check_constraints = ON")
            _edit(db, edit)
        return set()

    return setup


def _bad_working_path(sql: str):
    """A settled movie is in the backup; then one recorded path of its import, plan,
    or files is rewritten by `sql` in the working copy. Every member path still
    matches the tree."""

    def setup(env: Env, lock, tmp: Path) -> set[str]:
        _place(env, lock)
        _backup(env, tmp)
        with closing(sqlite3.connect(tmp / "working.db")) as db, db:
            assert db.execute(sql).rowcount > 0
        return set()

    return setup


def _settled_text_inode(env: Env, lock, tmp: Path) -> set[str]:
    """The backup's settled movie (whose removal completed later) records its video
    inode as text: an invalid record, never "missing", so no flag drops its rows."""
    rows = _stale_row_after_removal(env, lock, tmp)
    with closing(sqlite3.connect(tmp / "working.db")) as db, db:
        (movie,) = rows
        db.execute(
            "UPDATE candidate_files SET source_ino = 'i' || source_ino"
            " WHERE candidate_id = ? AND current_relpath LIKE '%.mkv'",
            (movie,),
        )
    return rows


def _current_edit(sql: str):
    """Rewrite recorded paths of the interrupted C2 group in the current DB."""

    def change(env: Env, _tmp: Path) -> None:
        with closing(sqlite3.connect(env.db)) as db, db:
            assert db.execute(sql).rowcount > 0

    return change


def _bad_current_path(sql: str):
    """A settled movie is in the backup and the current DB; then `sql` rewrites one
    recorded path in the current DB."""

    def setup(env: Env, lock, tmp: Path) -> set[str]:
        _place(env, lock)
        _backup(env, tmp)
        with closing(sqlite3.connect(env.db)) as db, db:
            assert db.execute(sql).rowcount > 0
        return set()

    return setup


# A recorded path whose bytes are not UTF-8: SQLite keeps them in a TEXT column.
_UNDECODABLE_TARGET = (
    "UPDATE imports SET target_relpath = CAST(x'4D6F766965732F612F62FF' AS TEXT)"
)


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "CaseProbe"
    probe.write_bytes(b"")
    try:
        return (directory / "caseprobe").exists()
    finally:
        probe.unlink()


INVALID_RECORD = (
    "keep media stopped: the databases hold invalid paths, identities, or removal"
    " members"
)

# (id, setup -> candidate ids whose rows are dropped, flags that resolve the first
#  exit 2 (a report line instead: nothing resolves it), moved out of intake, left
#  untouched)
_RESTORE_ROWS = [
    ("replaced_same_name", _c2(_replace_same_name), [QUARANTINE], {VIDEO}, set()),
    (
        "replaced_case_alias",
        _c2(_replace_case_alias),
        [QUARANTINE],
        {VIDEO.lower()},
        set(),
    ),
    ("member_at_other_path", _c2(_member_at_other_path), [QUARANTINE], {VIDEO}, set()),
    ("member_renamed", _c2(_member_renamed), [], {RENAMED}, set()),
    ("unrelated_drop", _c2(_unrelated_drop), [], {VIDEO}, {DROP}),
    ("no_unfinished_groups", _no_unfinished_groups, [], set(), {DROP}),
    (
        "reused_name_two_generations",
        _c2(_reused_name_two_generations),
        [QUARANTINE],
        {VIDEO},
        set(),
    ),
    (
        "removal_fragment_in_intake",
        _removal_fragment_in_intake,
        [QUARANTINE, DROP_ROWS],
        {FRAGMENT},
        set(),
    ),
    ("stale_row_after_removal", _stale_row_after_removal, [DROP_ROWS], set(), set()),
    ("escaping_settled_path", _escaping_settled_path, INVALID_RECORD, set(), set()),
    ("settled_text_inode", _settled_text_inode, INVALID_RECORD, set(), set()),
    *(
        (f"removal_{name}", _malformed_removal(edit), INVALID_RECORD, set(), set())
        for name, edit in ROSTER_EDITS.items()
    ),
    (
        "import_target_dot_dot",
        _bad_working_path("UPDATE imports SET target_relpath = 'Movies/../wrong'"),
        INVALID_RECORD,
        set(),
        set(),
    ),
    (
        "plan_target_outside_movies",
        _bad_working_path("UPDATE import_plans SET target_relpath = 'review/a/b.mkv'"),
        INVALID_RECORD,
        set(),
        set(),
    ),
    (
        "plan_staging_dot_dot",
        _bad_working_path("UPDATE import_plans SET staging_relpath = '.staging/../x'"),
        INVALID_RECORD,
        set(),
        set(),
    ),
    (
        "source_path_outside_its_area",
        _bad_working_path(
            "UPDATE candidate_files SET source_relpath = '.staging/x'"
            " WHERE current_relpath LIKE '%.mkv'"
        ),
        INVALID_RECORD,
        set(),
        set(),
    ),
    (
        "removal_text_inode",
        _malformed_removal(
            "UPDATE media_removal_members SET ino = 'i' || ino WHERE ordinal = 0"
        ),
        INVALID_RECORD,
        set(),
        set(),
    ),
    (
        "removal_real_dev",
        _malformed_removal("UPDATE media_removal_members SET dev = dev + 0.5"),
        INVALID_RECORD,
        set(),
        set(),
    ),
    (
        "removal_dot_dot_name",
        _malformed_removal(
            "UPDATE media_removal_members SET name = '..' WHERE ordinal = 0"
        ),
        INVALID_RECORD,
        set(),
        set(),
    ),
    *(
        (f"c2_{name}", _c2(_current_edit(sql)), INVALID_RECORD, set(), set())
        for name, sql in {
            "escaping_staging_path": (
                "UPDATE candidate_files SET current_relpath = '.staging/../wrong'"
                " WHERE capture_phase = 'captured'"
            ),
            # Each path is valid on its own but outside the area its durable state
            # (capture phase, candidate location, source path) puts it in.
            "captured_member_in_review": (
                "UPDATE candidate_files SET current_relpath = 'review/else/s.srt'"
                " WHERE capture_phase = 'captured'"
            ),
            "source_member_in_movies": (
                "UPDATE candidate_files SET current_relpath = 'Movies/else/v.mkv'"
                " WHERE capture_phase = 'source'"
            ),
        }.items()
    ),
    (
        "working_undecodable_target",
        _bad_working_path(_UNDECODABLE_TARGET),
        INVALID_RECORD,
        set(),
        set(),
    ),
    (
        "current_undecodable_target",
        _bad_current_path(_UNDECODABLE_TARGET),
        INVALID_RECORD,
        set(),
        set(),
    ),
]
_UNSETTLED_STATES = {"queued", "staging", "publishing", "blocked_space"}


@pytest.mark.parametrize(
    "setup,resolve,moved,untouched",
    [row[1:] for row in _RESTORE_ROWS],
    ids=[row[0] for row in _RESTORE_ROWS],
)
def test_restore_table(
    env, lock, tmp_path, monkeypatch, setup, resolve, moved, untouched
):
    """One evidence model over both DBs: intake is classified by inode against every
    unfinished C2 member and every removal hold, and settled rows are checked against
    the tree with validated, no-follow paths. Each row's first run (with apply and
    retire) exits 2 and changes nothing; each resolving flag is needed on its own;
    with all of them the run moves and syncs exactly `moved`, drops only the missing
    rows, and nothing comes back as a new drop after two real reconcile passes."""
    if setup is _RESTORE_ROWS[1][1] and not _case_insensitive(env.incoming):
        pytest.skip("test volume is case-sensitive: a case alias is another path")
    dropped = setup(env, lock, tmp_path)
    working = tmp_path / "working.db"

    def tree(directory: Path) -> dict[str, tuple[int, bytes]]:
        if not directory.is_dir():
            return {}
        return {
            str(p.relative_to(directory)): (p.stat().st_ino, p.read_bytes())
            for p in sorted(directory.rglob("*"))
            if p.is_file()
        }

    def dump(database: Path = working) -> dict[str, list]:
        with closing(sqlite3.connect(database)) as db:
            tables = [
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                    " AND name != 'library_dirty' ORDER BY name"
                )
            ]
            db.text_factory = bytes  # a row may hold text that is not UTF-8
            return {
                t: sorted(db.execute(f"SELECT * FROM {t}").fetchall()) for t in tables
            }

    def states(database: Path = working) -> dict[str, str]:
        with closing(sqlite3.connect(database)) as db:
            return dict(db.execute("SELECT id, state FROM candidates").fetchall())

    held_dir = env.root / ".staging" / restore_cli.HELD_DIR
    before = tree(env.incoming)
    movies = tree(env.root / "Movies")
    slots = tree(_private(env))
    planned, rows = states(), dump()
    real_fsync = os.fsync
    synced: list[int] = []

    def fsync(fd: int) -> None:
        synced.append(os.fstat(fd).st_ino)
        real_fsync(fd)

    def restore(*args: str) -> tuple[int, str]:
        out = io.StringIO()
        synced.clear()
        with monkeypatch.context() as m:
            m.setattr(restore_cli.os, "fsync", fsync)
            code = restore_cli.run_cli(
                ["--working", str(working), "--current", str(env.db), *args],
                config_loader=lambda: env.cfg,
                guard_factory=env.guard,
                stdout=out,
            )
        return code, out.getvalue()

    def unchanged() -> None:
        assert tree(env.incoming) == before and tree(held_dir) == {}
        assert dump() == rows and tree(env.root / "Movies") == movies

    flags = ["--apply", "--retire-unsettled-imports"]
    unwaivable = isinstance(resolve, str)
    if resolve != []:
        code, out = restore(*flags)
        assert code == 2, out
        if unwaivable:
            assert resolve in out, out
        unchanged()
    every = [QUARANTINE, DROP_ROWS]
    for missing in every if unwaivable else resolve:
        code, out = restore(*flags, *(f for f in every if f != missing))
        assert code == 2, out  # each resolving flag is needed on its own
        unchanged()
    if unwaivable:
        code, out = restore(*flags, *every)
        assert code == 2 and resolve in out, out
        unchanged()
        # Media restarted on the current DB instead: the live code fails closed on
        # the same record, so no intake file comes back as a new drop.
        known = set(states(env.db))
        _reconcile(env, lock, T0 + timedelta(seconds=400))
        _reconcile(env, lock, T0 + timedelta(seconds=520))
        intake_inodes = {ino for ino, _bytes in before.values()}
        with storage._tx(env.db) as db:
            files = db.execute(
                "SELECT candidate_id, source_ino FROM candidate_files"
            ).fetchall()
        assert not [c for c, ino in files if c not in known and ino in intake_inodes]
        return
    code, out = restore(*flags, *resolve)
    assert code == 0, out
    assert f"moved out of intake: {len(moved)}" in out
    assert tree(held_dir) == {name: before[name] for name in moved}
    assert tree(env.incoming) == {name: before[name] for name in untouched}
    # Intake and the held directory are synced on every apply, moved or not.
    assert env.incoming.stat().st_ino in synced
    assert not moved or held_dir.stat().st_ino in synced

    expected = {
        cid: "conflict" if state in _UNSETTLED_STATES else state
        for cid, state in planned.items()
        if cid not in dropped
    }
    assert states() == expected
    if DROP_ROWS in resolve and not [
        s for s in planned.values() if s in _UNSETTLED_STATES
    ]:
        # The drop is metadata only: the missing rows go, every other row stays.
        after = dump()
        assert after["media_removals"] == []
        for table, old in rows.items():
            if table != "media_removals":
                assert set(after[table]) <= set(old), table
        assert len(after["candidates"]) == len(rows["candidates"]) - len(dropped)
    _install(env, working)
    _reconcile(env, lock, T0 + timedelta(seconds=400))
    _reconcile(env, lock, T0 + timedelta(seconds=520))
    with storage._tx(env.db) as db:
        files = db.execute(
            "SELECT candidate_id, current_relpath, source_relpath, source_ino"
            " FROM candidate_files"
        ).fetchall()
    held_inodes = {ino for ino, _bytes in tree(held_dir).values()}
    # No new candidate takes up any held file or any part of the group; retired
    # candidates stay retired; the library and the removal slots are unchanged.
    assert not [
        (cid, current)
        for cid, current, source, ino in files
        if cid not in planned
        and (
            ino in held_inodes
            or any(p and STEM.lower() in p.lower() for p in (current, source))
        )
    ]
    assert {cid: states(env.db).get(cid) for cid in expected} == expected
    assert tree(env.root / "Movies") == movies
    assert tree(_private(env)) == slots
    assert tree(held_dir) == {name: before[name] for name in moved}


def test_restore_refuses_a_source_member_relabeled_outside_its_source(
    env, lock, tmp_path
):
    """The uncaptured video of an interrupted C2 group gets both recorded paths moved
    to `review/` outside its candidate's folder: not a source the importer accepts.
    Restore refuses it with every flag before any change. (The live code is not asked
    to detect a hand-made edit that forms another self-consistent state.)"""
    _c2(
        _current_edit(
            "UPDATE candidate_files SET current_relpath = 'review/else/v.mkv',"
            " source_relpath = 'review/else/v.mkv' WHERE capture_phase = 'source'"
        )
    )(env, lock, tmp_path)
    working = tmp_path / "working.db"
    db_before, intake_before = working.read_bytes(), sorted(os.listdir(env.incoming))
    out = io.StringIO()
    code = restore_cli.run_cli(
        ["--working", str(working), "--current", str(env.db), "--apply"]
        + ["--retire-unsettled-imports", QUARANTINE, DROP_ROWS],
        config_loader=lambda: env.cfg,
        guard_factory=env.guard,
        stdout=out,
    )
    assert code == 2 and INVALID_RECORD in out.getvalue(), out.getvalue()
    assert working.read_bytes() == db_before
    assert sorted(os.listdir(env.incoming)) == intake_before


@pytest.mark.parametrize("case", ["current_unreadable", "video_touched"])
def test_restore_refuses_a_partly_captured_group_it_cannot_resolve(
    env, lock, tmp_path, case
):
    stem = "Amber.Horizon.2001"
    video = env.incoming / f"{stem}.mkv"
    video.write_bytes(b"v" * 4096)
    (env.incoming / f"{stem}.en.srt").write_bytes(b"subtitle")
    _reconcile(env, lock, T0)  # the backup knows the whole group, still in intake
    working = tmp_path / "working.db"
    with (
        closing(sqlite3.connect(env.db)) as src,
        closing(sqlite3.connect(working)) as dst,
    ):
        src.backup(dst)

    def stop(step, _cid, _detail):
        if step == "after_capture_member_commit":
            raise _Interrupt

    with pytest.raises(_Interrupt):
        _reconcile(env, lock, T0 + timedelta(seconds=61), on_transition=stop)
    assert sorted(p.name for p in env.incoming.iterdir()) == [video.name]
    current = env.db
    if case == "current_unreadable":
        current = tmp_path / "garbage.db"
        current.write_bytes(b"not a database")
    else:
        os.utime(video, ns=(1, 1))  # the owned inode changed since C2 recorded it

    out = io.StringIO()
    code = restore_cli.run_cli(
        [
            "--working",
            str(working),
            "--current",
            str(current),
            "--apply",
            "--retire-unsettled-imports",
        ],
        config_loader=lambda: env.cfg,
        guard_factory=env.guard,
        stdout=out,
    )
    assert code == 2, out.getvalue()
    assert "unresolved intake entries: 1" in out.getvalue()
    assert video.read_bytes() == b"v" * 4096  # nothing moved


def test_failed_first_parent_sync_is_retried_by_the_next_claim(
    client, env, lock, monkeypatch
):
    """`mkdir` of the private directory succeeded but syncing `.staging` failed: the
    entry may not be durable. The next DELETE finds the directory and must sync the
    parent again before it claims."""
    movie, _clip = _place(env, lock)
    staging_ino = (env.root / ".staging").stat().st_ino
    real_fsync = os.fsync
    staging_syncs: list[bool] = []

    def fsync(fd: int) -> None:
        if os.fstat(fd).st_ino == staging_ino:
            fail = not staging_syncs
            staging_syncs.append(not fail)
            if fail:
                raise OSError(5, "simulated EIO")
        real_fsync(fd)

    monkeypatch.setattr(removals.os, "fsync", fsync)
    assert _delete(client, movie, _version(env, movie)).status_code == 503
    assert _private(env).is_dir() and _rows(env, "media_removals") == []
    assert (env.root / MOVIE).is_dir()

    assert _delete(client, movie, _version(env, movie)).status_code == 204
    assert staging_syncs[:2] == [False, True]
    assert not (env.root / MOVIE).exists() and _gone(env, movie)


@pytest.mark.parametrize("target", [".staging", "incoming"])
def test_restore_quarantine_retries_a_failed_sync(env, tmp_path, monkeypatch, target):
    """The first sync of `target` fails: for `.staging`, `mkdir` of the held
    directory succeeded but its entry may not be durable; for `incoming`, the rename
    out of intake succeeded but may not be durable. The rerun finds nothing left to
    move and must still sync both before it reports success."""
    drop = env.incoming / "Drop.2001.mkv"
    drop.write_bytes(b"d" * 512)
    working = tmp_path / "working.db"
    shutil.copy2(env.db, working)
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database")  # unreadable current: the drop is unresolved
    target_path = env.root / target
    held = env.root / ".staging" / restore_cli.HELD_DIR
    real_fsync = os.fsync
    syncs: list[bool] = []
    held_synced: list[int] = []

    def fsync(fd: int) -> None:
        ino = os.fstat(fd).st_ino
        if held.exists() and ino == held.stat().st_ino:
            held_synced.append(ino)
        if ino == target_path.stat().st_ino:
            fail = not syncs
            syncs.append(not fail)
            if fail:
                raise OSError(5, "simulated EIO")
        real_fsync(fd)

    monkeypatch.setattr(restore_cli.os, "fsync", fsync)

    def restore() -> tuple[int, str]:
        out = io.StringIO()
        code = restore_cli.run_cli(
            [
                "--working",
                str(working),
                "--current",
                str(garbage),
                "--apply",
                QUARANTINE,
            ],
            config_loader=lambda: env.cfg,
            guard_factory=env.guard,
            stdout=out,
        )
        return code, out.getvalue()

    code, out = restore()
    assert code == 3, out
    # Nothing moves past a failed held-directory parent sync.
    assert drop.exists() == (target == ".staging")
    held_synced.clear()
    code, out = restore()
    assert code == 0, out
    assert syncs[:2] == [False, True]
    assert held_synced
    assert (held / drop.name).read_bytes() == b"d" * 512 and not drop.exists()
