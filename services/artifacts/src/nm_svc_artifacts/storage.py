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
_FILE_COLUMNS = "id, name, mime, size, sha256, created_at, folder_id"
_FOLDER_COLUMNS = "id, parent_id, name, created_at"


class FolderNotFound(Exception):
    pass


class FolderConflict(Exception):
    pass


def _created_at():
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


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


def _unlink_best_effort(path: Path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _LOG.exception("Cannot remove %s", path)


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
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    mime TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS files_sha256 ON files (sha256);
                CREATE TABLE IF NOT EXISTS folders (
                    id TEXT PRIMARY KEY,
                    parent_id TEXT REFERENCES folders(id),
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (parent_id, name)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS folders_root_name
                    ON folders (name) WHERE parent_id IS NULL;
                CREATE TABLE IF NOT EXISTS artifact_trash_batches (
                    id TEXT PRIMARY KEY,
                    root_type TEXT,
                    root_id TEXT,
                    deleted_at TEXT
                );
                CREATE TABLE IF NOT EXISTS page_snapshots (
                    id TEXT PRIMARY KEY,
                    token TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pages (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    current_snapshot_id TEXT NOT NULL REFERENCES page_snapshots(id),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifact_previews (
                    artifact_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    snapshot_id TEXT NOT NULL UNIQUE REFERENCES page_snapshots(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS page_assets (
                    snapshot_id TEXT NOT NULL REFERENCES page_snapshots(id) ON DELETE CASCADE,
                    path TEXT NOT NULL,
                    mime TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY (snapshot_id, path)
                );
                CREATE INDEX IF NOT EXISTS page_assets_sha256 ON page_assets (sha256);
                CREATE VIEW IF NOT EXISTS blob_references AS
                    SELECT sha256 FROM files UNION ALL SELECT sha256 FROM page_assets;
            """)
            if not any(
                row["name"] == "folder_id"
                for row in db.execute("PRAGMA table_info(files)")
            ):
                db.execute(
                    "ALTER TABLE files ADD COLUMN folder_id TEXT REFERENCES folders(id)"
                )
            db.execute(
                "CREATE INDEX IF NOT EXISTS files_folder_id ON files (folder_id)"
            )

            for table in ("files", "folders"):
                columns = {
                    row["name"] for row in db.execute(f"PRAGMA table_info({table})")
                }
                for column in ("deleted_at", "trash_batch_id"):
                    if column not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
                db.execute(
                    f"CREATE INDEX IF NOT EXISTS {table}_trash ON {table} (deleted_at, trash_batch_id)"
                )

    def blob_path(self, sha: str) -> Path:
        return self.root / sha[:2] / sha

    def recover(self):
        for row in self.db.execute("SELECT id, sha256 FROM files"):
            sha = row["sha256"]
            if not self.blob_path(sha).is_file():
                _LOG.error("Missing blob %s for artifact %s", sha, row["id"])

        referenced = {
            row[0]
            for row in self.db.execute("SELECT DISTINCT sha256 FROM blob_references")
        }
        for entry in self.root.iterdir():
            if entry.is_symlink():
                continue
            if re.fullmatch(r"\.upload-[a-z0-9_]{8}", entry.name) and entry.is_file():
                _unlink_best_effort(entry)
            for blob in _shard_blobs(entry):
                if blob.name not in referenced:
                    self._retire_unreferenced(blob.name)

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

    def insert_artifact(self, file, name, mime, size, sha, folder_id, affected):
        self.get_folder(folder_id)
        record = {
            "id": uuid4().hex,
            "name": name,
            "mime": mime,
            "size": size,
            "sha256": sha,
            "created_at": _created_at(),
            "folder_id": folder_id,
        }
        affected.add(sha)
        self.install_blob(file, sha)
        self.db.execute(
            """INSERT INTO files (id, name, mime, size, sha256, created_at, folder_id)
               VALUES (:id, :name, :mime, :size, :sha256, :created_at, :folder_id)""",
            record,
        )
        return record

    @contextmanager
    def write_blobs(self):
        """Track installed and released digests; dispose of only unreferenced bytes."""
        affected = set()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            with self.db:
                yield affected
        finally:
            # After commit (or rollback), the surviving rows decide liveness.
            for sha in affected:
                self._retire(sha)

    def install_blob(self, file, sha: str):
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

    def _retire(self, sha: str):
        if self.db.execute(
            "SELECT 1 FROM blob_references WHERE sha256 = ? LIMIT 1", (sha,)
        ).fetchone():
            self._retired.discard(sha)
        else:
            self._retire_unreferenced(sha)

    def _retire_unreferenced(self, sha: str):
        if self._readers[sha]:
            self._retired.add(sha)
        else:
            self._retired.discard(sha)
            _unlink_best_effort(self.blob_path(sha))

    def get_folder(self, id: str | None):
        if id is None:
            return None
        row = self.db.execute(
            f"SELECT {_FOLDER_COLUMNS} FROM folders WHERE id = ? AND deleted_at IS NULL",
            (id,),
        ).fetchone()
        if row is None:
            raise FolderNotFound
        return dict(row)

    def _folder_path(self, id: str | None):
        path = []
        while (folder := self.get_folder(id)) is not None:
            path.append({"id": id, "name": folder["name"]})
            id = folder["parent_id"]
        path.reverse()
        return path

    @contextmanager
    def _unique_folder_write(self):
        try:
            with self.db:
                yield
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise FolderConflict("A folder with that name already exists here") from exc

    def create_folder(self, name: str, parent_id: str | None):
        self.get_folder(parent_id)
        record = {
            "id": uuid4().hex,
            "parent_id": parent_id,
            "name": name,
            "created_at": _created_at(),
        }
        with self._unique_folder_write():
            self.db.execute(
                """INSERT INTO folders (id, parent_id, name, created_at)
                   VALUES (:id, :parent_id, :name, :created_at)""",
                record,
            )
        return record

    def update_folder(self, id: str, changes: dict):
        folder = self.get_folder(id)
        if "parent_id" in changes and any(
            part["id"] == id for part in self._folder_path(changes["parent_id"])
        ):
            raise FolderConflict("Cannot move a folder into itself or a descendant")
        folder.update(changes)
        with self._unique_folder_write():
            self.db.execute(
                "UPDATE folders SET name = :name, parent_id = :parent_id WHERE id = :id",
                folder,
            )
        return folder

    def delete_folder(self, id: str):
        try:
            with self.db:
                if not self.db.execute(
                    "DELETE FROM folders WHERE id = ? AND deleted_at IS NULL", (id,)
                ).rowcount:
                    raise FolderNotFound
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
                raise
            raise FolderConflict("Folder is not empty") from exc

    def list(
        self, q: str, limit: int, offset: int, folder: str | None, everywhere: bool
    ):
        folder_id = folder or None
        path = self._folder_path(folder_id)
        folders = (
            []
            if everywhere
            else [
                dict(row)
                for row in self.db.execute(
                    f"SELECT {_FOLDER_COLUMNS} FROM folders WHERE parent_id IS ? AND deleted_at IS NULL ORDER BY casefold(name), name",
                    (folder_id,),
                )
            ]
        )
        if "\0" in q:
            return [], 0, folders, path
        clauses, params = ["deleted_at IS NULL"], []
        # An omitted folder keeps the flat feed used by activity and older clients.
        scoped = folder is not None and not everywhere
        if scoped:
            clauses.append("folder_id IS ?")
            params.append(folder_id)
        if q:
            pattern = (
                q.casefold()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            clauses.append("casefold(name) LIKE ? ESCAPE '\\'")
            params.append(f"%{pattern}%")
        where = "WHERE " + " AND ".join(clauses)
        total = self.db.execute(
            f"SELECT count(*) FROM files {where}", params
        ).fetchone()[0]
        # Keep unscoped pages in rowid order without sorting the whole active set.
        source = "files" if scoped else "files NOT INDEXED"
        rows = [
            dict(row)
            for row in self.db.execute(
                f"SELECT {_FILE_COLUMNS} FROM {source} {where} ORDER BY rowid DESC LIMIT ? OFFSET ?",
                (*params, limit, min(offset, total)),
            )
        ]
        if everywhere:
            paths = {folder_id: path}
            for row in rows:
                id = row["folder_id"]
                if id not in paths:
                    paths[id] = self._folder_path(id)
                row["folder_path"] = paths[id]
        return rows, total, folders, path

    def move_file(self, id: str, folder_id: str | None):
        self.get_folder(folder_id)
        with self.db:
            return self.db.execute(
                f"UPDATE files SET folder_id = ? WHERE id = ? AND deleted_at IS NULL RETURNING {_FILE_COLUMNS}",
                (folder_id, id),
            ).fetchone()

    def get(self, id: str):
        return self.db.execute(
            f"SELECT {_FILE_COLUMNS} FROM files WHERE id = ? AND deleted_at IS NULL",
            (id,),
        ).fetchone()

    def delete(self, id: str) -> bool:
        with self.write_blobs() as affected:
            row = self.get(id)
            if row is None:
                return False
            preview = self.db.execute(
                "SELECT snapshot_id FROM artifact_previews WHERE artifact_id = ?", (id,)
            ).fetchone()
            if preview is not None:
                self.remove_snapshot(preview["snapshot_id"], affected)
            self.db.execute("DELETE FROM files WHERE id = ?", (id,))
            affected.add(row["sha256"])
        return True

    def remove_snapshot(self, id: str, affected: set[str]) -> bool:
        affected.update(
            row[0]
            for row in self.db.execute(
                "SELECT sha256 FROM page_assets WHERE snapshot_id = ?", (id,)
            )
        )
        return bool(
            self.db.execute("DELETE FROM page_snapshots WHERE id = ?", (id,)).rowcount
        )

    @contextmanager
    def pin(self, id: str):
        with self.pin_blob(self.get(id)) as pinned:
            yield pinned

    @contextmanager
    def pin_blob(self, row):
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
                    self._retire(sha)
