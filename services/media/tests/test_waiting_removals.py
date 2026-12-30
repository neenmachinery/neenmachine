"""NM-309 PR3: removal of an import that has not begun to move (observing, queued,
blocked_space, a manual queue) through the public routes and the reconcile pass.

Real filesystem in a temp dir, real SQLite, real C1/C2; process kills via `os._exit`
in a child process. No sleeps.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_upload_env import Env, make_env
from nm_svc_media import removals, storage
from nm_svc_media.app import create_app
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinMovieMatch,
    JellyfinProbeResult,
    JellyfinSearchResult,
)
from nm_svc_media.mount import MountCheckResult
from nm_svc_media.reconciler import reconcile_once

API = "/media/api"
TESTS = Path(__file__).resolve().parent
T0 = datetime(2026, 1, 1, tzinfo=UTC)
VIDEO = "Amber.Horizon.2001.mkv"
SUB = "Amber.Horizon.2001.en.srt"


class _Jellyfin(JellyfinClient):
    def search_movies(self, config, *, title, year):
        if title == "Amber Horizon":
            match = JellyfinMovieMatch(
                title=title, year=year, provider_kind="tmdb", provider_id="1"
            )
            return JellyfinSearchResult(ok=True, items=(match,))
        return JellyfinSearchResult(ok=True, items=())


class _Halt(Exception):
    pass


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


@pytest.fixture
def lock() -> threading.Lock:
    return threading.Lock()


@pytest.fixture
def client(env: Env, lock):
    app = create_app(
        config_loader=lambda: env.cfg,
        mount_checker=lambda _c: MountCheckResult(ok=True, layout_verified=True),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable"),
        database=env.db,
        enable_scheduler=False,
        mount_guard_factory=env.guard,
        reconcile_lock=lock,
        upload_owner=threading.Lock(),
    )
    with TestClient(app) as c:
        yield c


def _reconcile(env: Env, lock, at: float, *, execute: bool = True, hook=None):
    return reconcile_once(
        config_loader=lambda: env.cfg,
        mount_guard_factory=env.guard,
        jellyfin_client=_Jellyfin(),
        database=env.db,
        now_fn=lambda: T0 + timedelta(seconds=at),
        deliver_outboxes=False,
        execute_plans=execute,
        on_transition=hook,
        lock=lock,
    )


def _rows(env: Env, sql: str) -> list[sqlite3.Row]:
    with storage._tx(env.db) as db:
        return db.execute(sql).fetchall()


def _only(env: Env) -> sqlite3.Row:
    (row,) = _rows(env, "SELECT id, state, location, version FROM candidates")
    return row


def _drop(env: Env, name: str, data: bytes) -> None:
    (env.incoming / name).write_bytes(data)


def _waiting(env: Env, lock, state: str, client) -> str:
    """One movie (video + subtitle) in `state`, its import not begun."""
    stem = "mystery_clip" if state == "manual_queue" else "Amber.Horizon.2001"
    _drop(env, f"{stem}.mkv", b"v" * 4096)
    _drop(env, f"{stem}.en.srt", b"subtitle")
    _reconcile(env, lock, 0)
    if state == "blocked_space":
        env.free[0] = 1  # below the reserve: C2 refuses before it makes anything
    if state != "observing":
        _reconcile(env, lock, 61, execute=state == "blocked_space")
    if state == "manual_queue":
        # Review placement first (no match), then the operator queues it by hand.
        cid = _only(env)["id"]
        _reconcile(env, lock, 62)
        assert (_only(env)["state"], _only(env)["location"]) == ("review", "review")
        r = client.post(
            f"{API}/candidates/{cid}/import",
            json={
                "expected_version": _only(env)["version"],
                "title": "Amber Horizon",
                "year": 2001,
            },
        )
        assert r.status_code == 202, r.text
        state = "queued"
    row = _only(env)
    assert row["state"] == state
    return row["id"]


def _library_row(client, cid: str) -> dict | None:
    body = client.get(f"{API}/library").json()
    rows = [r for s in ("review", "library") for r in body[s]["items"]]
    return next((r for r in rows if r["id"] == cid), None)


def _delete(client, cid: str, version: int):
    return client.delete(
        f"{API}/candidates/{cid}", headers={"if-match": f'"{version}"'}
    )


def _slots(env: Env) -> list[str]:
    private = env.root / ".staging" / removals.PRIVATE_DIR
    return os.listdir(private) if private.exists() else []


def _tree(env: Env) -> list[str]:
    return sorted(
        str(p.relative_to(env.root))
        for p in env.root.rglob("*")
        if p.is_file() or p.is_symlink()
    )


def _all_gone(env: Env, lock, at: float) -> None:
    """Files, record and intent gone, and two later passes admit nothing again."""
    assert _tree(env) == []
    assert _rows(env, "SELECT id FROM candidates") == []
    assert _rows(env, "SELECT * FROM media_removals") == []
    assert _slots(env) == []
    _reconcile(env, lock, at)
    _reconcile(env, lock, at + 61)
    assert _rows(env, "SELECT id FROM candidates") == [] and _tree(env) == []
    # Nothing was in the library: no Jellyfin refresh is made due.
    assert _rows(env, "SELECT * FROM library_dirty") == []


# --- removal rows -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "issue"),
    [
        ("observing", None),
        ("queued", None),
        ("blocked_space", "space_reserve"),
        ("manual_queue", None),
    ],
)
def test_remove_a_waiting_import(client, env, lock, state, issue):
    cid = _waiting(env, lock, state, client)
    row = _library_row(client, cid)
    assert row is not None
    assert (row["state"], row["issue"], row["can_remove"]) == ("importing", issue, True)
    env.free[0] = 10**12
    assert _delete(client, cid, row["version"]).status_code == 204
    assert _library_row(client, cid) is None
    _all_gone(env, lock, 200)


def test_a_completed_upload_of_a_removed_file_stays_hidden(client, env, lock):
    cid = _waiting(env, lock, "observing", client)
    st = os.lstat(env.incoming / VIDEO)
    with storage._tx(env.db, write=True) as db:
        db.execute(
            "INSERT INTO web_uploads (id, client_id, phase, name, size, volume_dev,"
            " file_ino, mtime_ns, final_leaf, updated_at, expires_at) VALUES"
            " (?, ?, 'complete', NULL, ?, ?, ?, ?, ?, 'now', '9999-01-01T00:00:00Z')",
            (
                "f" * 32,
                "0" * 36,
                st.st_size,
                st.st_dev,
                st.st_ino,
                st.st_mtime_ns,
                VIDEO,
            ),
        )
    ids = [r["id"] for r in client.get(f"{API}/library").json()["library"]["items"]]
    assert ids == [cid]  # the candidate stands in for its upload
    assert _delete(client, cid, _only(env)["version"]).status_code == 204
    assert client.get(f"{API}/library").json()["library"]["items"] == []
    assert client.get(f"{API}/uploads/{'f' * 32}").json()["candidate_id"] == cid


def test_an_empty_staging_dir_c2_made_is_cleared(client, env, lock):
    cid = _waiting(env, lock, "queued", client)
    (env.root / ".staging" / cid / "ready").mkdir(parents=True)
    assert _delete(client, cid, _only(env)["version"]).status_code == 204
    assert not (env.root / ".staging" / cid).exists()
    _all_gone(env, lock, 200)


def test_a_started_move_refuses_and_changes_nothing(client, env, lock):
    cid = _waiting(env, lock, "queued", client)
    moved = env.root / ".staging" / cid / "ready" / "Amber Horizon (2001).en.srt"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"subtitle")
    before = _tree(env)
    r = _delete(client, cid, _only(env)["version"])
    assert (r.status_code, r.json()["code"]) == (409, "item_busy")
    assert _tree(env) == before and _only(env)["state"] == "queued"
    assert _rows(env, "SELECT * FROM media_removals") == [] and _slots(env) == []


def test_removal_refuses_while_the_importer_is_staging(client, env, lock):
    cid = _waiting(env, lock, "queued", client)
    queued_version = _only(env)["version"]

    def hook(event, candidate_id, _path):
        if event == "after_capture_member_commit":
            raise _Halt

    with pytest.raises(_Halt):
        _reconcile(env, lock, 120, hook=hook)
    row = _only(env)
    assert row["state"] == "staging"
    assert _library_row(client, cid)["can_remove"] is False
    before = _tree(env)
    for version, code in (
        (queued_version, "version_conflict"),
        (row["version"], "item_busy"),
    ):
        r = _delete(client, cid, version)
        assert (r.status_code, r.json()["code"]) == (409, code)
    assert _tree(env) == before and _rows(env, "SELECT * FROM media_removals") == []
    # The importer finishes the move; the movie is then removable.
    _reconcile(env, lock, 180)
    assert _only(env)["state"] == "imported"
    assert _library_row(client, cid)["can_remove"] is True


def test_a_file_still_changing_is_kept(client, env, lock):
    cid = _waiting(env, lock, "observing", client)
    with (env.incoming / VIDEO).open("ab") as f:
        f.write(b"more")
    r = _delete(client, cid, _only(env)["version"])
    assert (r.status_code, r.json()["code"]) == (409, "media_changed")
    assert (env.incoming / VIDEO).stat().st_size == 4100
    assert _rows(env, "SELECT * FROM media_removals") == [] and _slots(env) == []


def test_a_refused_claim_leaves_no_slot(client, env, lock):
    """A publishing upload owns a member: the claim refuses after it made the slot."""
    cid = _waiting(env, lock, "observing", client)
    st = os.lstat(env.incoming / VIDEO)
    with storage._tx(env.db, write=True) as db:
        db.execute(
            "INSERT INTO web_uploads (id, client_id, phase, name, size, volume_dev,"
            " file_ino, mtime_ns, final_leaf, updated_at, expires_at) VALUES"
            " (?, ?, 'publishing', ?, ?, ?, ?, 1, ?, 'now', 'later')",
            ("f" * 32, "0" * 36, VIDEO, st.st_size, st.st_dev, st.st_ino, VIDEO),
        )
    r = _delete(client, cid, _only(env)["version"])
    assert (r.status_code, r.json()["code"]) == (409, "item_busy")
    assert sorted(os.listdir(env.incoming)) == sorted([VIDEO, SUB])
    assert _rows(env, "SELECT * FROM media_removals") == [] and _slots(env) == []


# --- crash after the intent, then restart ---------------------------------------------

KILL_BEFORE_MOVE = (
    "PosixMediaFilesystem.rename_exclusive = lambda *a, **k: os._exit(9)",
    [0],
)
KILL_AFTER_ONE_MOVE = (
    """
_rename = PosixMediaFilesystem.rename_exclusive
def _one(self, *a, **k):
    _rename(self, *a, **k)
    os._exit(9)
PosixMediaFilesystem.rename_exclusive = _one
""",
    [1],  # one of the two members, whichever moved first
)
KILL_AFTER_MOVE = (
    "removals.Removals._commit_captured = lambda self, i: os._exit(9)",
    [2],
)
KILL_BEFORE_COMMIT = (  # members unlinked and the slot gone
    "removals.Removals._commit_removed = lambda self, i: os._exit(9)",
    [],
)


@pytest.mark.parametrize(
    ("patch", "phase"),
    [
        (KILL_BEFORE_MOVE, "claimed"),
        (KILL_AFTER_ONE_MOVE, "claimed"),
        (KILL_AFTER_MOVE, "claimed"),
        (KILL_BEFORE_COMMIT, "captured"),
    ],
)
@pytest.mark.parametrize("state", ["observing", "queued"])
def test_kill_after_the_intent_then_restart_finishes_it(
    client, env, lock, state, patch, phase
):
    cid = _waiting(env, lock, state, client)
    script = f"""
import os, sys, threading
sys.path.insert(0, {str(TESTS)!r})
from pathlib import Path
from media_upload_env import make_env
from nm_svc_media import removals
from nm_svc_media.fs import PosixMediaFilesystem
env = make_env(Path({str(env.tmp)!r}), init=False)
{patch[0]}
r = removals.Removals(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
                      database=env.db, reconcile=threading.Lock())
r.remove({cid!r}, {_only(env)["version"]})
os._exit(3)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 9, proc.stderr.decode()[-2000:]
    (intent,) = _rows(env, "SELECT phase FROM media_removals")
    assert intent["phase"] == phase and _only(env)["id"] == cid
    private = env.root / ".staging" / removals.PRIVATE_DIR
    assert [len(os.listdir(private / s)) for s in _slots(env)] == patch[1]
    # The restarted pass replays the intent before C1 or C2 sees the files.
    _reconcile(env, lock, 200)
    _all_gone(env, lock, 300)


# --- a held incoming path never stops intake --------------------------------------

OTHER = "Other.Film.1999.mkv"


def _replace(env: Env, name: str, data: bytes) -> None:
    """A new file at `name` (new inode), as an editor's save makes it."""
    tmp = env.root / "replace.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, env.incoming / name)


def _candidates(env: Env) -> list[tuple]:
    return [
        tuple(r)
        for r in _rows(
            env,
            "SELECT c.id, c.state, c.version, f.current_relpath, f.source_ino"
            " FROM candidates c JOIN candidate_files f ON f.candidate_id = c.id"
            " ORDER BY c.id, f.current_relpath",
        )
    ]


def _held_pass_keeps_intake(
    env: Env, lock, cid: str, at: float, caplog, *, drop=None
) -> None:
    """The held candidate and its conflict intent stay as they are; the new file at
    its path is left alone, and an unrelated drop is still registered."""
    held = _candidates(env)
    intent = [tuple(r) for r in _rows(env, "SELECT * FROM media_removals")]
    (drop or (lambda: _drop(env, OTHER, b"o" * 4096)))()
    _reconcile(env, lock, at)
    _reconcile(env, lock, at + 61, execute=False)
    assert [tuple(r) for r in _rows(env, "SELECT * FROM media_removals")] == intent
    assert [c for c in _candidates(env) if c[0] == cid] == held
    others = [c for c in _candidates(env) if c[0] != cid]
    assert [(c[1], c[3]) for c in others] == [
        ("staging", f"incoming/{OTHER}")
    ]  # planned (review)
    assert (env.incoming / SUB).read_bytes() == b"new subtitle"
    assert "observe_skipped" not in caplog.text  # held by rule, not by the fallback


def test_a_new_file_at_a_held_path_does_not_stop_intake(
    client, env, lock, monkeypatch, caplog
):
    cid = _waiting(env, lock, "observing", client)
    claim = removals.Removals._claim

    def claim_then_edit(self, *a, **k):
        claim(self, *a, **k)
        _replace(env, SUB, b"new subtitle")  # saved while the removal runs

    monkeypatch.setattr(removals.Removals, "_claim", claim_then_edit)
    r = _delete(client, cid, _only(env)["version"])
    assert (r.status_code, r.json()["code"]) == (409, "media_changed")
    ((phase, conflict),) = _rows(env, "SELECT phase, conflict FROM media_removals")
    assert (phase, conflict) == ("claimed", 1)
    _held_pass_keeps_intake(env, lock, cid, 200, caplog)


def test_an_unrelated_drop_on_a_replaced_member_inode_is_not_held(
    client, env, lock, monkeypatch, caplog
):
    # A replaced member's inode number can come back as a new, unrelated file (ext4
    # reuses freed inodes; CI saw it under xdist). Keep the old inode alive aside and
    # turn it into the unrelated drop, so that reuse happens every run.
    cid = _waiting(env, lock, "observing", client)
    claim = removals.Removals._claim
    aside = env.root / "aside.tmp"

    def claim_then_replace(self, *a, **k):
        claim(self, *a, **k)
        os.rename(env.incoming / SUB, aside)  # the member's inode leaves incoming
        (env.incoming / SUB).write_bytes(b"new subtitle")

    def drop_on_the_old_inode():
        ino = os.lstat(aside).st_ino
        aside.write_bytes(b"o" * 4096)  # another file now, same (dev, ino)
        os.rename(aside, env.incoming / OTHER)
        assert os.lstat(env.incoming / OTHER).st_ino == ino

    monkeypatch.setattr(removals.Removals, "_claim", claim_then_replace)
    r = _delete(client, cid, _only(env)["version"])
    assert (r.status_code, r.json()["code"]) == (409, "media_changed")
    ((phase, conflict),) = _rows(env, "SELECT phase, conflict FROM media_removals")
    assert (phase, conflict) == ("claimed", 1)
    _held_pass_keeps_intake(env, lock, cid, 200, caplog, drop=drop_on_the_old_inode)


def test_kill_after_the_claim_then_a_member_replaced(client, env, lock, caplog):
    cid = _waiting(env, lock, "observing", client)
    script = f"""
import os, sys, threading
sys.path.insert(0, {str(TESTS)!r})
from pathlib import Path
from media_upload_env import make_env
from nm_svc_media import removals
from nm_svc_media.fs import PosixMediaFilesystem
env = make_env(Path({str(env.tmp)!r}), init=False)
{KILL_BEFORE_MOVE[0]}
r = removals.Removals(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
                      database=env.db, reconcile=threading.Lock())
r.remove({cid!r}, {_only(env)["version"]})
os._exit(3)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 9, proc.stderr.decode()[-2000:]
    _replace(env, SUB, b"new subtitle")
    # The restarted pass replays the intent, finds the change, and keeps it held.
    _reconcile(env, lock, 200)
    ((phase, conflict),) = _rows(env, "SELECT phase, conflict FROM media_removals")
    assert (phase, conflict) == ("claimed", 1)
    _held_pass_keeps_intake(env, lock, cid, 300, caplog)


def test_a_member_edited_while_another_hashes_leaves_no_intent(
    client, env, lock, monkeypatch
):
    cid = _waiting(env, lock, "observing", client)
    hashed: list[str] = []
    real = removals.hash_observed_file

    def hash_then_edit(parent_fd, obs, **k):
        result = real(parent_fd, obs, **k)
        hashed.append(obs.basename)
        if len(hashed) == 2:  # the first member was checked; it changes now
            _replace(env, hashed[0], b"edited")
        return result

    monkeypatch.setattr(removals, "hash_observed_file", hash_then_edit)
    r = _delete(client, cid, _only(env)["version"])
    assert (r.status_code, r.json()["code"]) == (409, "media_changed")
    assert _rows(env, "SELECT * FROM media_removals") == [] and _slots(env) == []
    assert _only(env)["id"] == cid


# --- a finished upload C1 has not registered yet ------------------------------------


def _uploaded(client, name: str = VIDEO, data: bytes = b"u" * 4096) -> str:
    """One finished browser upload in `incoming/`, before any C1 pass."""
    uid = client.post(
        f"{API}/uploads",
        json={"client_id": str(uuid.uuid4()), "name": name, "size": len(data)},
    ).json()["id"]
    r = client.patch(
        f"{API}/uploads/{uid}",
        content=data,
        headers={
            "content-type": "application/octet-stream",
            "upload-offset": "0",
            "upload-length": str(len(data)),
        },
    )
    assert r.status_code == 200, r.text
    assert client.post(f"{API}/uploads/{uid}/complete").json()["state"] == "complete"
    return uid


def test_remove_a_waiting_upload(client, env, lock):
    uid = _uploaded(client)
    row = _library_row(client, uid)
    assert row is not None
    assert (row["state"], row["issue"], row["can_remove"]) == ("waiting", None, True)
    assert _delete(client, uid, row["version"]).status_code == 204
    # The file and its receipt are gone: no row, and the upload reads as canceled.
    assert _library_row(client, uid) is None
    assert client.get(f"{API}/uploads/{uid}").status_code == 410
    _all_gone(env, lock, 0)
    # A repeated confirm is a no-op, not a second removal.
    assert _delete(client, uid, row["version"]).status_code == 204


def test_a_waiting_upload_the_importer_claimed_is_refused(client, env, lock):
    uid = _uploaded(client)
    version = _library_row(client, uid)["version"]
    _reconcile(env, lock, 0)  # C1 registers the file before the confirm arrives
    cid = _only(env)["id"]
    r = _delete(client, uid, version)
    assert (r.status_code, r.json()["code"]) == (409, "import_started")
    # Nothing changed: the importing row stands in its place and can be removed.
    assert _tree(env) == [f"incoming/{VIDEO}"]
    assert _rows(env, "SELECT * FROM media_removals") == [] and _slots(env) == []
    assert _library_row(client, uid) is None
    row = _library_row(client, cid)
    assert (row["state"], row["can_remove"]) == ("importing", True)
    assert client.get(f"{API}/uploads/{uid}").json()["candidate_id"] == cid


def test_a_waiting_upload_changed_on_disk_is_kept(client, env, lock):
    uid = _uploaded(client)
    version = _library_row(client, uid)["version"]
    _replace(env, VIDEO, b"another file")
    r = _delete(client, uid, version)
    assert (r.status_code, r.json()["code"]) == (409, "media_changed")
    assert (env.incoming / VIDEO).read_bytes() == b"another file"
    assert _rows(env, "SELECT * FROM media_removals") == [] and _slots(env) == []


@pytest.mark.parametrize(
    "patch", [KILL_BEFORE_MOVE, KILL_AFTER_MOVE, KILL_BEFORE_COMMIT]
)
def test_kill_while_removing_a_waiting_upload_then_restart_finishes_it(
    client, env, lock, patch
):
    uid = _uploaded(client)
    script = f"""
import os, sys, threading
sys.path.insert(0, {str(TESTS)!r})
from pathlib import Path
from media_upload_env import make_env
from nm_svc_media import removals
from nm_svc_media.fs import PosixMediaFilesystem
env = make_env(Path({str(env.tmp)!r}), init=False)
{patch[0]}
r = removals.Removals(config_loader=lambda: env.cfg, mount_guard_factory=env.guard,
                      database=env.db, reconcile=threading.Lock())
r.remove({uid!r}, removals.UPLOAD_VERSION)
os._exit(3)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 9, proc.stderr.decode()[-2000:]
    assert _library_row(client, uid)["issue"] == "removal_pending"
    # The restarted pass replays the intent before C1 sees the file.
    _reconcile(env, lock, 0)
    assert _library_row(client, uid) is None
    _all_gone(env, lock, 100)
