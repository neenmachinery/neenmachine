import sqlite3
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest
from nm_svc_artifacts.app import api
from nm_svc_artifacts.storage import Storage


@pytest.mark.parametrize("state", ["empty", "legacy", "partial"])
def test_expand_trash_schema_under_concurrent_startup(tmp_path, state):
    path = tmp_path / "artifacts.db"
    root = tmp_path / "blobs"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        if state != "empty":
            db.executescript("""
                CREATE TABLE files (id TEXT PRIMARY KEY, name TEXT NOT NULL, mime TEXT NOT NULL,
                    size INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
                    scratch TEXT);
                INSERT INTO files (id, name, mime, size, sha256, created_at, scratch)
                    VALUES ('f', 'legacy.txt', 'text/plain', 1, 'digest', 'stamp', 'keep me');
            """)
        if state == "partial":
            db.executescript("""
                CREATE TABLE folders (id TEXT PRIMARY KEY, parent_id TEXT REFERENCES folders(id),
                    name TEXT NOT NULL, created_at TEXT NOT NULL,
                    trash_batch_id TEXT, scratch TEXT, UNIQUE (parent_id, name));
                ALTER TABLE files ADD COLUMN deleted_at TEXT;
                CREATE TABLE artifact_trash_batches (
                    id TEXT PRIMARY KEY, root_type TEXT, root_id TEXT, deleted_at TEXT
                );
                INSERT INTO artifact_trash_batches (id, root_type, root_id, deleted_at)
                    VALUES ('prior', 'file', 'f', 'stamp');
                UPDATE files SET deleted_at = 'stamp' WHERE id = 'f';
            """)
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
        for table in ("files", "folders"):
            columns = {
                row[1]: tuple(row[2:])
                for row in db.execute(f"PRAGMA table_info({table})")
            }
            assert columns.get("deleted_at") == ("TEXT", 0, None, 0), (
                f"{table} needs nullable deleted_at"
            )
            assert columns.get("trash_batch_id") == ("TEXT", 0, None, 0)
            indexes = {row[1] for row in db.execute(f"PRAGMA index_list({table})")}
            assert f"{table}_trash" in indexes
            assert [
                row[2] for row in db.execute(f"PRAGMA index_info({table}_trash)")
            ] == ["deleted_at", "trash_batch_id"]
        assert [
            row[1] for row in db.execute("PRAGMA table_info(artifact_trash_batches)")
        ] == ["id", "root_type", "root_id", "deleted_at"]
        before = list(db.iterdump())
        store = Storage(db, root)
        assert list(db.iterdump()) == before
        if state != "empty":
            assert tuple(
                db.execute("SELECT scratch, trash_batch_id FROM files").fetchone()
            ) == ("keep me", None)
        if state == "partial":
            assert store.get("f") is None
            assert (
                db.execute("SELECT id FROM artifact_trash_batches").fetchone()[0]
                == "prior"
            )
            assert "scratch" in {
                row[1] for row in db.execute("PRAGMA table_info(folders)")
            }
        elif state == "legacy":
            assert store.get("f")["name"] == "legacy.txt"
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_no_trash_behavior_is_exposed():
    assert all(
        part not in route.path
        for route in api.routes
        for part in ("trash", "restore", "purge")
    )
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
