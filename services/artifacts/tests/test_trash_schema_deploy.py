import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from nm_svc_artifacts.storage import Storage

VERIFIER = Path(__file__).resolve().parents[1] / "check" / "trash_schema_deploy.py"
# Production's pre-expansion shape: folders ends with a table constraint, files does not.
PRE_EXPANSION = """
CREATE TABLE files (id TEXT PRIMARY KEY, name TEXT NOT NULL, mime TEXT NOT NULL,
    size INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
    folder_id TEXT REFERENCES folders(id));
CREATE INDEX files_sha256 ON files (sha256);
CREATE INDEX files_folder_id ON files (folder_id);
CREATE TABLE folders (id TEXT PRIMARY KEY, parent_id TEXT REFERENCES folders(id),
    name TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (parent_id, name)
);
CREATE UNIQUE INDEX folders_root_name ON folders (name) WHERE parent_id IS NULL;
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
"""


def verifier(*args):
    env = {k: v for k, v in os.environ.items() if k != "NM_ARTIFACTS_DIR"}
    return subprocess.run(
        [sys.executable, VERIFIER, *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("drift", "failure"),
    [
        (None, None),
        ("UPDATE folders SET name = 'renamed'", "folders.hash"),
        ("ALTER TABLE files ADD COLUMN extra TEXT", "schema.sql_unchanged:files"),
    ],
)
def test_verify_expanded_on_production_shape(tmp_path, drift, failure):
    data = tmp_path / "artifacts"
    body = b"hello"
    digest = sha256(body).hexdigest()
    (data / "blobs" / digest[:2]).mkdir(parents=True)
    (data / "blobs" / digest[:2] / digest).write_bytes(body)
    with closing(sqlite3.connect(data / "artifacts.db")) as db:
        db.executescript(PRE_EXPANSION)
        with db:
            db.execute(
                "INSERT INTO folders (id, parent_id, name, created_at)"
                " VALUES ('d', NULL, 'docs', 'stamp')"
            )
            db.execute(
                "INSERT INTO files (id, name, mime, size, sha256, created_at, folder_id)"
                " VALUES ('f', 'a.txt', 'text/plain', 5, ?, 'stamp', 'd')",
                (digest,),
            )
    pre = tmp_path / "pre.json"
    captured = verifier("capture", data, pre)
    assert captured.returncode == 0, captured.stderr

    # Keep the expanding connection open in WAL mode, like a running service.
    with closing(sqlite3.connect(data / "artifacts.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        Storage(db, data / "blobs")
        if drift:
            with db:
                db.execute(drift)
        result = verifier("verify-expanded", data, pre)

    if drift is None:
        assert result.returncode == 0, result.stderr
        assert verifier("capture", data, tmp_path / "again.json").returncode == 1
    else:
        assert (result.returncode, result.stderr) == (
            1,
            f"FAIL verify-expanded: {failure}\n",
        )
