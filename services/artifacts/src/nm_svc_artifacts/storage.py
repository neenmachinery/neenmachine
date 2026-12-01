"""Own the relationship between SQLite artifacts and content-addressed blobs."""

import logging
import os
import re
import sqlite3
import stat
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

_LOG = logging.getLogger(__name__)


def _sync_dir(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _make_root(path: Path):
    if not path.is_dir():
        _make_root(path.parent)
        path.mkdir(exist_ok=True)
        _sync_dir(path.parent)


def _shard_blobs(shard: Path):
    if not re.fullmatch(r"[0-9a-f]{2}", shard.name) or not shard.is_dir():
        return
    for blob in shard.iterdir():
        if (
            blob.name.startswith(shard.name)
            and re.fullmatch(r"[0-9a-f]{64}", blob.name)
            and not blob.is_symlink()
            and blob.is_file()
        ):
            yield blob


class Storage:
    # The same storage thread owns SQLite, publication, and reader bookkeeping.
    def __init__(self, db: sqlite3.Connection, root: Path):
        self.db = db
        self.root = root
        self._readers = Counter()
        self._retired = set()
        _make_root(root)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.create_function("casefold", 1, str.casefold, deterministic=True)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS files (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                mime TEXT NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS files_sha256 ON files (sha256);
        """)

    def blob_path(self, sha: str) -> Path:
        return self.root / sha[:2] / sha

    def recover(self):
        referenced = set()
        for row in self.db.execute("SELECT id, sha256 FROM files"):
            sha = row["sha256"]
            referenced.add(sha)
            if not self.blob_path(sha).is_file():
                _LOG.error("Missing blob %s for artifact %s", sha, row["id"])

        for entry in self.root.iterdir():
            if entry.is_symlink():
                continue
            if re.fullmatch(r"\.upload-[a-z0-9_]{8}", entry.name) and entry.is_file():
                entry.unlink()
            for blob in _shard_blobs(entry):
                if blob.name not in referenced:
                    blob.unlink()

    @contextmanager
    def stage(self):
        temp = None
        try:
            with NamedTemporaryFile(
                dir=self.root, prefix=".upload-", delete=False
            ) as file:
                temp = Path(file.name)
                yield file
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def add(self, file, name: str, mime: str, size: int, sha: str):
        record = {
            "id": uuid4().hex,
            "name": name,
            "mime": mime,
            "size": size,
            "sha256": sha,
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        path = self.blob_path(sha)
        if not path.exists():
            file.flush()
            os.fsync(file.fileno())
            file.close()
            new_shard = not path.parent.exists()
            path.parent.mkdir(exist_ok=True)
            try:
                Path(file.name).replace(path)
                _sync_dir(path.parent)
                if new_shard:
                    _sync_dir(self.root)
            except OSError:
                path.unlink(missing_ok=True)
                if new_shard:
                    path.parent.rmdir()
                raise
        with self.db:
            self.db.execute(
                "INSERT INTO files VALUES (:id, :name, :mime, :size, :sha256, :created_at)",
                record,
            )
        self._retired.discard(sha)
        return record

    def list(self, q: str, limit: int, offset: int):
        if "\0" in q:
            return [], 0
        pattern = (
            q.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        params = (f"%{pattern}%",)
        where = "WHERE casefold(name) LIKE ? ESCAPE '\\'" if q else ""
        params = params if q else ()
        total = self.db.execute(
            f"SELECT count(*) FROM files {where}", params
        ).fetchone()[0]
        rows = self.db.execute(
            f"SELECT * FROM files {where} ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (*params, limit, min(offset, total)),
        )
        return rows.fetchall(), total

    def get(self, id: str):
        return self.db.execute("SELECT * FROM files WHERE id = ?", (id,)).fetchone()

    def _unlink_retired_blob(self, sha: str):
        try:
            self.blob_path(sha).unlink(missing_ok=True)
        except OSError:
            _LOG.exception("Cannot remove retired blob %s", sha)

    def delete(self, id: str) -> bool:
        row = self.get(id)
        if row is None:
            return False
        sha = row["sha256"]
        with self.db:
            self.db.execute("DELETE FROM files WHERE id = ?", (row["id"],))
            shared = self.db.execute(
                "SELECT 1 FROM files WHERE sha256 = ? LIMIT 1", (sha,)
            ).fetchone()
        if not shared:
            if self._readers[sha]:
                self._retired.add(sha)
            else:
                self._unlink_retired_blob(sha)
        return True

    @contextmanager
    def pin(self, id: str):
        row = self.get(id)
        if row is None:
            yield None
            return
        sha = row["sha256"]
        path = self.blob_path(sha)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Not a regular blob: {sha}")
        # FileResponse opens the path asynchronously; keep it until readers finish.
        self._readers[sha] += 1
        try:
            yield row, path, info
        finally:
            self._readers[sha] -= 1
            if not self._readers[sha]:
                del self._readers[sha]
                if sha in self._retired:
                    self._retired.remove(sha)
                    self._unlink_retired_blob(sha)
