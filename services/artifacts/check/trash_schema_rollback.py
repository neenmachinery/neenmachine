"""Scratch-only expansion/rollback proof. Pass a fresh detached slice-14 worktree
(after `uv sync --locked` there) to `uv run --locked python <this-script> <worktree>`.
No input databases, backup paths, running services, or repository .env files are used.
"""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from shutil import copytree, which
from tempfile import TemporaryDirectory
from unittest.mock import patch

_FLOOR = "8bb230e4cfea41b348e437d427ffc9c9e32fcd53"
_SEED = """
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from nm_core import db
from nm_svc_artifacts import app

for module in (db, app):
    assert Path(module.__file__).resolve().is_relative_to(Path.cwd()), module.__file__
print('predecessor imports:', app.__file__, db.__file__)
name = sys.argv[1]
with TestClient(app.app) as client:
    files = '/artifacts/api/files'
    folder = client.post('/artifacts/api/folders', json={'name': name})
    assert folder.status_code == 201, folder.text
    folder = folder.json()['id']
    body = name.encode()
    uploaded = client.post(files, params={'folder': folder},
                           files={'file': (name + '.txt', body)})
    assert uploaded.status_code == 201, uploaded.text
    id = uploaded.json()['id']
    listing = client.get(files, params={'folder': folder}).json()
    assert listing['path'] == [{'id': folder, 'name': name}]
    assert listing['total'] == 1 and listing['items'] == [uploaded.json()]
    assert client.get(f'{files}/{id}').json() == uploaded.json()
    assert client.get(f'{files}/{id}/raw').content == body
    expected = {'baseline.txt', name + '.txt'}
    assert {item['name'] for item in client.get(files).json()['items']} == expected
"""


def snapshot(source, dest):
    dest.mkdir()
    with (
        closing(
            sqlite3.connect((source / "artifacts.db").as_uri() + "?mode=ro", uri=True)
        ) as db,
        closing(sqlite3.connect(dest / "artifacts.db")) as copy,
    ):
        db.backup(copy)
        assert copy.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    copytree(source / "blobs", dest / "blobs")


def inventory(data):
    blobs = {}
    for path in (data / "blobs").rglob("*"):
        assert not path.is_symlink(), path
        if path.is_dir():
            continue
        assert path.is_file(), path
        content = path.read_bytes()
        digest = sha256(content).hexdigest()
        assert (path.parent.name, path.name) == (digest[:2], digest)
        blobs[digest] = len(content)
    with closing(
        sqlite3.connect((data / "artifacts.db").as_uri() + "?mode=ro", uri=True)
    ) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert all(
            digest in blobs
            for (digest,) in db.execute("SELECT sha256 FROM blob_references")
        )
        return list(db.iterdump()), blobs


def main(predecessor):
    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=predecessor, text=True
        ).strip()

    assert sys.flags.optimize == 0, "assertions must be enabled"
    assert Path(git("rev-parse", "--show-toplevel")) == predecessor
    assert git("rev-parse", "HEAD") == _FLOOR
    assert not git("status", "--porcelain"), "predecessor must be unchanged"
    uv = which("uv")
    assert uv, "uv is required"
    with TemporaryDirectory(prefix="nm-trash-schema-") as temp:
        scratch = Path(temp).resolve()

        def config(data):
            return {
                "PATH": os.environ["PATH"],
                "NM_HOME": str(scratch),
                "NM_DATA_DIR": str(data.parent),
                "NM_PAGES_ORIGIN": "https://pages.test:10000",
            }

        source = scratch / "source" / "artifacts"
        work = scratch / "work" / "artifacts"
        backup = scratch / "backup" / "artifacts"
        restored = scratch / "restored" / "artifacts"

        def predecessor_creates(data, name):
            subprocess.run(
                [uv, "run", "--locked", "--no-sync", "python", "-I", "-c", _SEED, name],
                cwd=predecessor,
                env=config(data),
                check=True,
                timeout=30,
            )

        predecessor_creates(source, "baseline")
        baseline = inventory(source)
        work.parent.mkdir()
        snapshot(source, work)
        assert inventory(work) == baseline
        backup.parent.mkdir()
        snapshot(work, backup)
        assert inventory(backup) == baseline

        with patch.dict(os.environ, config(work), clear=True):
            from nm_svc_artifacts import app

            checkout = Path(__file__).resolve().parents[3]
            assert Path(app.__file__).resolve().is_relative_to(checkout), app.__file__
            print("expand import:", app.__file__)
            with app.open_publisher(work / "blobs") as publisher:
                store = publisher.storage
                ((id, parent),) = store.db.execute("SELECT id, folder_id FROM files")
                assert store.get(id)["name"] == "baseline.txt"
                assert store.get_folder(parent)["name"] == "baseline"
                with store.db as db:
                    db.execute(
                        """INSERT INTO artifact_trash_batches (id, root_type, root_id, deleted_at)
                                  VALUES ('scratch', 'file', ?, '2026-01-01T00:00:00Z')""",
                        (id,),
                    )
                    db.execute(
                        """UPDATE files SET deleted_at = '2026-01-01T00:00:00Z',
                                  trash_batch_id = 'scratch' WHERE id = ?""",
                        (id,),
                    )
                assert store.get(id) is None
                assert store.list("", 50, 0, parent, False)[:2] == ([], 0)
            assert inventory(work)[1] == baseline[1]
            predecessor_creates(work, "legacy-on-expanded")
            with app.open_publisher(work / "blobs") as publisher:
                assert publisher.storage.list("", 50, 0, None, True)[1] == 1

        restored.parent.mkdir()
        snapshot(backup, restored)
        assert inventory(restored) == baseline, "restored schema, rows, or blobs differ"
        assert inventory(source) == baseline, "source changed"
        blobs = baseline[1]
        print(
            f"PASS: restored exact SQLite schema/rows and {len(blobs)} blob(s), {sum(blobs.values())} bytes"
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
