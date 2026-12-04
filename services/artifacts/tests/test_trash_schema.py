import os
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest
from nm_svc_artifacts.storage import Storage, folders_rebuilt

BODY = b"hello"
DIGEST = sha256(BODY).hexdigest()
# The artifacts schema exactly as the floor (af58a0e) left it.
_FLOOR = f"""
    CREATE TABLE files (id TEXT PRIMARY KEY, name TEXT NOT NULL, mime TEXT NOT NULL,
        size INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
        folder_id TEXT REFERENCES folders(id), deleted_at TEXT, trash_batch_id TEXT);
    CREATE INDEX files_sha256 ON files (sha256);
    CREATE INDEX files_folder_id ON files (folder_id);
    CREATE INDEX files_trash ON files (deleted_at, trash_batch_id);
    CREATE TABLE folders (id TEXT PRIMARY KEY, parent_id TEXT REFERENCES folders(id),
        name TEXT NOT NULL, created_at TEXT NOT NULL, deleted_at TEXT, trash_batch_id TEXT,
        UNIQUE (parent_id, name));
    CREATE UNIQUE INDEX folders_root_name ON folders (name) WHERE parent_id IS NULL;
    CREATE INDEX folders_trash ON folders (deleted_at, trash_batch_id);
    CREATE TABLE artifact_trash_batches (id TEXT PRIMARY KEY, root_type TEXT, root_id TEXT,
        deleted_at TEXT);
    CREATE TABLE page_snapshots (id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL);
    CREATE TABLE pages (id TEXT PRIMARY KEY, title TEXT NOT NULL,
        current_snapshot_id TEXT NOT NULL REFERENCES page_snapshots(id),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE artifact_previews (
        artifact_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        snapshot_id TEXT NOT NULL UNIQUE REFERENCES page_snapshots(id) ON DELETE CASCADE);
    CREATE TABLE page_assets (
        snapshot_id TEXT NOT NULL REFERENCES page_snapshots(id) ON DELETE CASCADE,
        path TEXT NOT NULL, mime TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
        PRIMARY KEY (snapshot_id, path));
    CREATE INDEX page_assets_sha256 ON page_assets (sha256);
    CREATE VIEW blob_references AS
        SELECT sha256 FROM files UNION ALL SELECT sha256 FROM page_assets;
    INSERT INTO folders (id, parent_id, name, created_at, deleted_at, trash_batch_id)
        VALUES ('a', NULL, 'drafts', 's', NULL, NULL), ('z', 'a', 'gone', 's', NULL, NULL),
            ('c', 'a', 'old', 's', 'stamp', 'batch');
    -- A gap in the rowids, so the rebuild must copy them rather than renumber.
    DELETE FROM folders WHERE id = 'z';
    INSERT INTO folders (id, parent_id, name, created_at, deleted_at, trash_batch_id)
        VALUES ('b', 'a', 'drafts', 's', NULL, NULL);
    INSERT INTO artifact_trash_batches (id, root_type, root_id, deleted_at)
        VALUES ('batch', 'folder', 'c', 'stamp');
    INSERT INTO files (id, name, mime, size, sha256, created_at, folder_id, deleted_at, trash_batch_id)
        VALUES ('f', 'x.txt', 'text/plain', {len(BODY)}, '{DIGEST}', 's', 'b', NULL, NULL);
"""
VERIFIER = Path(__file__).resolve().parents[1] / "check" / "folders_rebuild_deploy.py"


def _folder_rows(db):
    return [
        tuple(row)
        for row in db.execute(
            "SELECT rowid, id, parent_id, name, created_at, deleted_at, trash_batch_id FROM folders ORDER BY rowid"
        )
    ]


@pytest.mark.parametrize("state", ["empty", "legacy", "floor", "rebuilt"])
def test_startup_leaves_folders_unique_among_active_siblings(tmp_path, state):
    path = tmp_path / "artifacts.db"
    root = tmp_path / "blobs"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        if state == "legacy":
            db.executescript("""
                CREATE TABLE files (id TEXT PRIMARY KEY, name TEXT NOT NULL, mime TEXT NOT NULL,
                    size INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
                    scratch TEXT);
                INSERT INTO files (id, name, mime, size, sha256, created_at, scratch)
                    VALUES ('f', 'legacy.txt', 'text/plain', 1, 'digest', 'stamp', 'keep me');
            """)
        if state in ("floor", "rebuilt"):
            db.executescript(_FLOOR)
            floor_rows = _folder_rows(db)
        if state == "rebuilt":
            Storage(db, root)
    barrier = Barrier(2)

    def start():
        with closing(sqlite3.connect(path)) as db:
            barrier.wait(timeout=5)
            Storage(db, root)

    with ThreadPoolExecutor(2) as workers:
        starts = [workers.submit(start) for _ in range(2)]
        for future in starts:
            future.result(timeout=10)

    with closing(sqlite3.connect(path)) as db:
        assert folders_rebuilt(db)
        assert sorted(row[1] for row in db.execute("PRAGMA index_list(folders)")) == [
            "folders_root_name",
            "folders_trash",
            "sqlite_autoindex_folders_1",
        ]
        assert not any(
            row[3] == "u" for row in db.execute("PRAGMA index_list(folders)")
        ), "a table UNIQUE would make trashed folders reserve their name"
        for table in ("files", "folders"):
            assert [
                row[2:5] for row in db.execute(f"PRAGMA foreign_key_list({table})")
            ] == [("folders", "folder_id" if table == "files" else "parent_id", "id")]
            columns = {
                row[1]: tuple(row[2:])
                for row in db.execute(f"PRAGMA table_info({table})")
            }
            assert columns.get("deleted_at") == ("TEXT", 0, None, 0)
            assert columns.get("trash_batch_id") == ("TEXT", 0, None, 0)
        assert [row[1] for row in db.execute("PRAGMA table_info(folders)")] == [
            "id",
            "parent_id",
            "name",
            "created_at",
            "deleted_at",
            "trash_batch_id",
        ]
        if state in ("floor", "rebuilt"):
            assert _folder_rows(db) == floor_rows, "rows and rowids survive"
        before = list(db.iterdump())
        store = Storage(db, root)
        assert list(db.iterdump()) == before
        if state == "legacy":
            assert store.get("f")["name"] == "legacy.txt"
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

        insert = "INSERT INTO folders (id, parent_id, name, created_at, deleted_at) VALUES (?, ?, 'twin', 's', ?)"
        with db:
            db.execute(
                "INSERT INTO folders (id, name, created_at) VALUES ('p', 'holder', 's')"
            )
            for parent in (None, "p"):
                db.execute(insert, (f"gone-{parent}", parent, "stamp"))
                db.execute(insert, (f"live-{parent}", parent, None))
        for parent in (None, "p"):
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute(insert, (f"dup-{parent}", parent, None))
            db.rollback()


def test_failed_rebuild_rolls_back_and_restart_succeeds(tmp_path):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        db.executescript(_FLOOR)
        before = list(db.iterdump())

        def interrupt(action, name, *_):
            if action == sqlite3.SQLITE_DROP_TABLE and name == "folders":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(interrupt)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            Storage(db, tmp_path / "blobs")
        db.set_authorizer(None)
        assert list(db.iterdump()) == before
        assert not folders_rebuilt(db)
        Storage(db, tmp_path / "blobs")
        assert folders_rebuilt(db)


def test_rebuild_aborts_on_a_broken_reference(tmp_path):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        db.executescript(_FLOOR + "UPDATE files SET folder_id = 'gone';")
        before = list(db.iterdump())
        with pytest.raises(sqlite3.IntegrityError, match="1 foreign key problems"):
            Storage(db, tmp_path / "blobs")
        assert list(db.iterdump()) == before


def test_purge_is_not_scheduled():
    manifest = Path(__file__).resolve().parents[1] / "service.toml"
    assert not tomllib.loads(manifest.read_text()).get("schedule")


def test_interrupted_expansion_rolls_back(tmp_path):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        db.execute(
            "CREATE TABLE files (id TEXT PRIMARY KEY, sha256 TEXT, scratch TEXT)"
        )
        with db:
            db.execute(
                "INSERT INTO files (id, sha256, scratch) VALUES ('f', 'digest', 'keep me')"
            )
        before = list(db.iterdump())

        def interrupt(action, name, *_):
            if action == sqlite3.SQLITE_CREATE_INDEX and name == "folders_trash":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(interrupt)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            Storage(db, tmp_path / "blobs")
        db.set_authorizer(None)
        assert list(db.iterdump()) == before
        Storage(db, tmp_path / "blobs")
        assert db.execute(
            "SELECT scratch, deleted_at, trash_batch_id FROM files"
        ).fetchone()[:] == ("keep me", None, None)


def verifier(*args):
    env = {k: v for k, v in os.environ.items() if k != "NM_ARTIFACTS_DIR"}
    result = subprocess.run(
        [sys.executable, VERIFIER, *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    return result.returncode, (result.stdout + result.stderr).strip()


def test_deploy_verifier_follows_the_real_rebuild(tmp_path):
    data = tmp_path / "artifacts"
    (data / "blobs" / DIGEST[:2]).mkdir(parents=True)
    (data / "blobs" / DIGEST[:2] / DIGEST).write_bytes(BODY)
    db_path = data / "artifacts.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript(_FLOOR)
    shutil.copy(db_path, tmp_path / "snapshot.db")
    pre = tmp_path / "pre.json"
    passed = ": 7 tables, 1 blobs, 5 bytes"
    assert verifier("capture", data, pre) == (0, "PASS capture" + passed)

    # Keep the rebuilding connection open in WAL mode, like a running service.
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        Storage(db, data / "blobs")
        assert verifier("verify-rebuilt", data, pre) == (
            0,
            "PASS verify-rebuilt" + passed,
        )
        assert verifier("verify-restored", data, pre) == (
            1,
            "FAIL verify-restored: restored.schema",
        )
        assert verifier("capture", data, tmp_path / "again.json")[0] == 1
        with db:
            db.execute("UPDATE folders SET name = 'renamed' WHERE id = 'c'")
        assert verifier("verify-rebuilt", data, pre) == (
            1,
            "FAIL verify-rebuilt: folders.hash",
        )

    for suffix in ("-wal", "-shm"):
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
    shutil.copy(tmp_path / "snapshot.db", db_path)
    assert verifier("verify-restored", data, pre) == (
        0,
        "PASS verify-restored" + passed,
    )
