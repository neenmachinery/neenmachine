"""Own the relationship between SQLite artifacts and content-addressed blobs."""

import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


class Storage:
    # All calls stay on the single worker's event-loop thread. A mutation has
    # no await between its SQLite and filesystem operations.
    def __init__(self, db: sqlite3.Connection, root: Path):
        self.db = db
        self.root = root
        self._readers = Counter()
        self._retired = set()
        db.row_factory = sqlite3.Row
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

    def add(self, temp: Path, name: str, mime: str, size: int, sha: str):
        record = {
            "id": uuid4().hex,
            "name": name,
            "mime": mime,
            "size": size,
            "sha256": sha,
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        path = self.blob_path(sha)
        with self.db:
            self.db.execute(
                "INSERT INTO files VALUES (:id, :name, :mime, :size, :sha256, :created_at)",
                record,
            )
            if not path.exists():
                path.parent.mkdir(exist_ok=True)
                temp.replace(path)
        self._retired.discard(sha)
        return record

    def list(self, q: str, limit: int, offset: int):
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
        return rows, total

    def get(self, id: str):
        return self.db.execute("SELECT * FROM files WHERE id = ?", (id,)).fetchone()

    def delete(self, row: sqlite3.Row):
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
                self.blob_path(sha).unlink(missing_ok=True)

    @contextmanager
    def pin_blob(self, sha: str):
        # FileResponse opens the path asynchronously; keep it until readers finish.
        self._readers[sha] += 1
        try:
            yield
        finally:
            self._readers[sha] -= 1
            if not self._readers[sha]:
                del self._readers[sha]
                if sha in self._retired:
                    self._retired.remove(sha)
                    self.blob_path(sha).unlink(missing_ok=True)
