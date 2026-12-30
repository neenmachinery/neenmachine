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
from media_upload_env import TEST_UUID, Env, make_env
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
from nm_svc_media.uploads import UploadAuthority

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
        upload_owner=threading.Lock(),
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
        holds=_authority(env, lock).holds,
        fs=fs,
    )


def _authority(env: Env, lock) -> UploadAuthority:
    return UploadAuthority(
        config_loader=lambda: env.cfg,
        mount_guard_factory=env.guard,
        database=env.db,
        owner=threading.Lock(),
        reconcile=lock,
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
from nm_svc_media.uploads import UploadAuthority
env = make_env(Path({str(env.tmp)!r}), init=False)
{patch}
lock = threading.Lock()
auth = UploadAuthority(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
                       database=env.db, owner=threading.Lock(), reconcile=lock)
r = removals.Removals(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
                      database=env.db, reconcile=lock, holds=auth.holds)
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
    # One hold view: the removal's members are in it, as for an upload intent.
    held = storage.get_candidate_detail(clip, database=env.db).candidate.files
    assert _authority(env, lock).holds().covers(held)
    # Imported hold: C3 deliveries and the link job skip it.
    assert len(storage.list_pending_outbox_items(database=env.db)) == 2
    with storage._tx(env.db, write=True) as db:
        db.execute(
            "INSERT INTO media_removals SELECT ?, ?, phase, 1, ?, 1, volume_dev,"
            " private_ino, parent_ino, 'x', dir_ino, '[]', created_at, updated_at"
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
            assert release.wait(10)
            return super().verify_regular_file(*a, **k)

    first = threading.Thread(
        target=_remover(env, lock, Slow()).remove,
        args=(movie, _version(env, movie)),
    )
    first.start()
    try:
        assert hashing.wait(10)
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
        first.join(10)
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
        holds=_authority(env, lock).holds,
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
            " 'x', 1, '[]', 'now', 'now')",
            (movie, "e" * 32),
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

    code, out = restore(before)
    assert code == 0 and "removal slots kept: 1" in out
    code, out = restore(during)
    assert code == 1 and "removal intents to strip: 1" in out
    assert restore(during, "--apply")[0] == 0
    _install(env, during)
    assert _rows(env, "media_removals") == [] and _dirty(env)[1] == 1
    _reconcile(env, lock, T0 + timedelta(seconds=200))
    # Nothing replays against the slot: its bytes stay, the record stays.
    assert {p.name: p.read_bytes() for p in (_private(env) / slot).iterdir()} == kept
    assert not _gone(env, movie)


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
    assert restore("--apply", "--retire-unsettled-imports")[0] == 0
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
    with (
        closing(sqlite3.connect(env.db)) as src,
        closing(sqlite3.connect(tmp / "working.db")) as dst,
    ):
        src.backup(dst)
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


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "CaseProbe"
    probe.write_bytes(b"")
    try:
        return (directory / "caseprobe").exists()
    finally:
        probe.unlink()


# (id, C2 group interrupted mid-capture, change before restore, needs
#  --quarantine-unresolved, moved out of intake, left untouched)
_INTAKE_ROWS = [
    ("replaced_same_name", True, _replace_same_name, True, {VIDEO}, set()),
    ("replaced_case_alias", True, _replace_case_alias, True, {VIDEO.lower()}, set()),
    ("member_at_other_path", True, _member_at_other_path, True, {VIDEO}, set()),
    ("member_renamed", True, _member_renamed, False, {RENAMED}, set()),
    ("unrelated_drop", True, _unrelated_drop, False, {VIDEO}, {DROP}),
    ("no_unfinished_groups", False, _unrelated_drop, False, set(), {DROP}),
    (
        "reused_name_two_generations",
        True,
        _reused_name_two_generations,
        True,
        {VIDEO},
        set(),
    ),
]


@pytest.mark.parametrize(
    "group,change,quarantine,moved,untouched",
    [row[1:] for row in _INTAKE_ROWS],
    ids=[row[0] for row in _INTAKE_ROWS],
)
def test_restore_classifies_intake_by_inode(
    env, lock, tmp_path, group, change, quarantine, moved, untouched
):
    """The backup predates the whole C2 group; C2 stopped after capturing the subtitle,
    leaving the video in `incoming/`. Restore classifies intake by what each recorded
    path resolves to, never by name: a different identity at a recorded path is
    unresolved (exit 2 unless quarantined), an exact member anywhere else is a proven
    input that leaves intake, anything else stays. No part of the group may come back
    as a new drop."""
    if change is _replace_case_alias and not _case_insensitive(env.incoming):
        pytest.skip("test volume is case-sensitive: a case alias is another path")
    if group:
        (env.incoming / VIDEO).write_bytes(b"v" * 4096)
        (env.incoming / f"{STEM}.en.srt").write_bytes(b"subtitle")
    working = tmp_path / "working.db"
    with (
        closing(sqlite3.connect(env.db)) as src,
        closing(sqlite3.connect(working)) as dst,
    ):
        src.backup(dst)  # before C1 saw the drop
    if group:
        _reconcile(env, lock, T0)
        with pytest.raises(_Interrupt):
            _reconcile(
                env,
                lock,
                T0 + timedelta(seconds=61),
                on_transition=_stop_after_first_capture,
            )
        assert [p.name for p in env.incoming.iterdir()] == [VIDEO]
    change(env, tmp_path)

    def tree(directory: Path) -> dict[str, tuple[int, bytes]]:
        if not directory.is_dir():
            return {}
        return {p.name: (p.stat().st_ino, p.read_bytes()) for p in directory.iterdir()}

    before = tree(env.incoming)
    movies = {
        p: p.read_bytes() for p in (env.root / "Movies").rglob("*") if p.is_file()
    }
    held_dir = env.root / ".staging" / ".web-uploads" / restore_cli.HELD_DIR

    def states(database: Path = working) -> dict[str, str]:
        with closing(sqlite3.connect(database)) as db:
            return dict(db.execute("SELECT id, state FROM candidates").fetchall())

    planned = states()

    def restore(*args: str) -> tuple[int, str]:
        out = io.StringIO()
        code = restore_cli.run_cli(
            ["--working", str(working), "--current", str(env.db), *args],
            config_loader=lambda: env.cfg,
            guard_factory=env.guard,
            stdout=out,
        )
        return code, out.getvalue()

    flags = ["--apply", "--retire-unsettled-imports"]
    code, out = restore(*flags)
    if quarantine:
        assert code == 2, out  # a recorded path holds another identity
        assert "unresolved intake entries: 1" in out
        assert tree(env.incoming) == before and tree(held_dir) == {}
        assert states() == planned
        code, out = restore(*flags, "--quarantine-unresolved")
    assert code == 0, out
    assert f"moved out of intake: {len(moved)}" in out
    assert tree(held_dir) == {name: before[name] for name in moved}
    assert tree(env.incoming) == {name: before[name] for name in untouched}

    retired = states()
    assert retired == {cid: "conflict" for cid in planned}
    _install(env, working)
    _reconcile(env, lock, T0 + timedelta(seconds=400))
    _reconcile(env, lock, T0 + timedelta(seconds=520))
    with storage._tx(env.db) as db:
        paths = db.execute(
            "SELECT candidate_id, current_relpath, source_relpath FROM candidate_files"
        ).fetchall()
    # No new candidate takes up any part of the group; the retired ones stay retired.
    assert not [
        p
        for cid, *row in paths
        for p in row
        if cid not in retired and p and STEM.lower() in p.lower()
    ]
    assert {cid: states(env.db).get(cid) for cid in retired} == retired
    assert {
        p: p.read_bytes() for p in (env.root / "Movies").rglob("*") if p.is_file()
    } == movies
    assert tree(held_dir) == {name: before[name] for name in moved}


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


@pytest.mark.parametrize("parent", [".staging", ".web-uploads"])
def test_restore_quarantine_retries_a_failed_first_parent_sync(
    env, tmp_path, monkeypatch, parent
):
    """`mkdir` of a private directory succeeded but syncing its parent failed: the
    entry may not be durable. The rerun finds the directory and must sync the parent
    again before it moves any file out of intake."""
    drop = env.incoming / "Drop.2001.mkv"
    drop.write_bytes(b"d" * 512)
    working = tmp_path / "working.db"
    shutil.copy2(env.db, working)
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database")  # unreadable current: the drop is unresolved
    private = env.root / ".staging" / ".web-uploads"
    shutil.rmtree(private, ignore_errors=True)
    parent_path = env.root / ".staging" if parent == ".staging" else private
    real_fsync = os.fsync
    syncs: list[bool] = []

    def fsync(fd: int) -> None:
        if parent_path.exists() and os.fstat(fd).st_ino == parent_path.stat().st_ino:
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
                "--quarantine-unresolved",
            ],
            config_loader=lambda: env.cfg,
            guard_factory=env.guard,
            stdout=out,
        )
        return code, out.getvalue()

    code, out = restore()
    assert code == 3, out
    assert drop.read_bytes() == b"d" * 512  # nothing moved past the failed sync
    code, out = restore()
    assert code == 0, out
    assert syncs[:2] == [False, True]
    held = private / restore_cli.HELD_DIR / drop.name
    assert held.read_bytes() == b"d" * 512 and not drop.exists()
