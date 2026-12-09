"""Build immutable capability snapshots on the artifacts storage worker."""

import json
import re
import secrets
import stat
import zlib
from contextlib import closing, contextmanager
from copy import copy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath
from struct import Struct
from typing import BinaryIO
from unicodedata import category, is_normalized
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_MAX_COMMENT, ZIP_STORED, BadZipFile, ZipFile

from nm_core.db import transaction

from .page_manifest import (
    COVER_TYPES,
    MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    SNIFF_BYTES,
    TAIL_BYTES,
    ManifestError,
    cut_off,
    html_title,
    parse_manifest,
    raster_type,
)
from .presentation import is_html, mime_type
from .storage import PAGE_METADATA_COLUMNS, PAGE_STATE_COLUMNS, Storage, _created_at

MAX_ARCHIVE_BYTES = MAX_ASSET_BYTES = 100 * 1024**2
MAX_SNAPSHOT_BYTES = 250 * 1024**2
MAX_FILES = 2000
MAX_PATH_BYTES = 512
MAX_PATH_SEGMENTS = 20
_CHUNK = 64 * 1024
_CENTRAL_ENTRY = Struct("<4s24x3H12x")
_ZIP_FOOTER_SCAN = ZIP_MAX_COMMENT + 22
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_DEFAULT_TITLE_SUFFIX = re.compile(r"\.(?:html?|zip)$", re.IGNORECASE)
_BASE = re.compile(rb"<base(?=[\t\n\f\r />])", re.IGNORECASE)


# A blank index.html would publish as a blank page.
EMPTY_INDEX = "the page's HTML is empty"


class InvalidBundle(ValueError):
    pass


class ArtifactNotFound(Exception):
    pass


class PageNotFound(Exception):
    pass


class PublicationCancelled(Exception):
    pass


@dataclass(frozen=True)
class UploadSource:
    name: str
    file: BinaryIO  # Seekable, already staged by the caller; not owned here.


@dataclass(frozen=True)
class ArtifactSource:
    id: str


@dataclass(frozen=True)
class FolderSource:
    id: str


@dataclass(frozen=True)
class Snapshot:
    id: str
    token: str
    title: str | None = None  # From page.json, if it names one.
    html_title: str | None = None  # From index.html's <title>, if it has one.


class _ZipInput:
    def __init__(self, file: BinaryIO, size: int):
        self._file = file
        self._size = size
        self.seek = file.seek
        self.seekable = file.seekable
        self.tell = file.tell
        self.preflight = True

    def read(self, size: int = -1) -> bytes:
        # During open, ZipFile's only read larger than its footer search is the
        # bulk directory read. Let ZipFile find it (including ZIP64 offsets).
        if self.preflight and size > _ZIP_FOOTER_SCAN:
            self._preflight_directory(size)
        return self._file.read(size)

    def _preflight_directory(self, size: int) -> None:
        start = self.tell()
        end = start + size
        if end > self._size:
            raise BadZipFile("Truncated central directory")
        for _ in range(MAX_FILES):
            if self.tell() == end:
                break
            header = self._file.read(_CENTRAL_ENTRY.size)
            if len(header) != _CENTRAL_ENTRY.size:
                raise BadZipFile("Truncated central directory")
            signature, name, extra, comment = _CENTRAL_ENTRY.unpack(header)
            if signature != b"PK\x01\x02" or self.seek(name + extra + comment, 1) > end:
                raise BadZipFile("Invalid central directory entry")
        if self.tell() != end:
            raise InvalidBundle("ZIP has too many entries")
        self.seek(start)


def _valid_path(path: str) -> bool:
    if any(category(char) in {"Cc", "Cf", "Cs"} for char in path):
        return False
    parts = path.split("/")
    return (
        len(path.encode("utf-8")) <= MAX_PATH_BYTES
        and len(parts) <= MAX_PATH_SEGMENTS
        and not any(part in {"", ".", ".."} for part in parts)
        and "\\" not in path
        and not re.search(r"%[0-9a-fA-F]{2}|^[A-Za-z]:", path)
        and is_normalized("NFC", path)
    )


def _skip_metadata(path: str, directory: bool) -> bool:
    return (
        (directory and path == "__MACOSX")
        or path.startswith("__MACOSX/")
        or (not directory and path.rsplit("/", 1)[-1] == ".DS_Store")
    )


def _mime(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix == ".map":
        return "application/json"
    return mime_type(f"asset{suffix}", "")


def _read_asset(file: BinaryIO, size: int, html: bool, target: BinaryIO | None = None):
    digest = sha256()
    tail = b""
    remaining = size
    while chunk := file.read(min(_CHUNK, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise InvalidBundle("Asset size does not match")
        if html:
            # Also catch NUL-padded spellings in UTF-16 HTML, across chunk boundaries.
            window = tail + chunk.replace(b"\0", b"")
            if _BASE.search(window):
                raise InvalidBundle("HTML must not contain <base>")
            tail = window[-5:]
        if target is not None:
            target.write(chunk)
        digest.update(chunk)
    if remaining:
        raise InvalidBundle("Asset size does not match")
    return digest.hexdigest()


_PAGE_FACTS = f"""
    SELECT p.id, p.title, p.created_at, p.updated_at, p.last_opened_at, p.done_at,
           p.progress_json,
           SUM(a.size) AS size, COUNT(*) AS file_count,
           {", ".join(f"s.{column}" for column in PAGE_METADATA_COLUMNS)},
           (SELECT c.sha256 FROM page_assets c
            WHERE c.snapshot_id = s.id AND c.path = s.cover_path) AS cover_sha256
    FROM pages p JOIN page_snapshots s ON s.id = p.current_snapshot_id
    JOIN page_assets a ON a.snapshot_id = s.id
"""


class PagePublisher:
    """Call on the owning storage worker; opening pins bytes until context exit."""

    def __init__(self, storage: Storage):
        self.storage = storage

    def backfill_artifact_previews(self):
        # Fail startup rather than advertise an interactive URL without a valid snapshot.
        with self.storage.write_blobs() as affected:
            rows = self.storage.db.execute("""
                SELECT f.id, f.name FROM files f
                WHERE f.deleted_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM artifact_previews p WHERE p.artifact_id = f.id)
                ORDER BY f.id
            """)
            for row in rows:
                if is_html(row["name"]):
                    try:
                        self._add_preview(row["id"], affected)
                    except (InvalidBundle, OSError) as exc:
                        raise RuntimeError(
                            f"Cannot backfill HTML preview for artifact {row['id']}"
                        ) from exc

    def create_snapshot(self, source: UploadSource | ArtifactSource | FolderSource):
        with self.storage.write_blobs() as affected:
            return self._create_snapshot(source, affected)

    def add_artifact(self, file, name, mime, size, digest, folder_id=None):
        with self.storage.write_blobs() as affected:
            return self._add_artifact(
                file, name, mime, size, digest, folder_id, affected
            )

    def _add_artifact(self, file, name, mime, size, digest, folder_id, affected):
        row = self.storage.insert_artifact(
            file, name, mime, size, digest, folder_id, affected
        )
        if is_html(name):
            self._add_preview(row["id"], affected)
        return row

    def _add_preview(self, id, affected):
        preview = self._create_snapshot(ArtifactSource(id), affected)
        self.storage.db.execute(
            "INSERT INTO artifact_previews (artifact_id, snapshot_id) VALUES (?, ?)",
            (id, preview.id),
        )

    def create(self, source, title, cancelled=None):
        db = self.storage.db
        id = uuid4().hex
        with self.storage.write_blobs() as affected:
            snapshot = self._create_snapshot(source, affected)
            if title is None:
                name = self._source_name(source)
                title = (
                    snapshot.title
                    or snapshot.html_title
                    or _DEFAULT_TITLE_SUFFIX.sub("", name)
                    or name
                )
            now = _created_at()
            db.execute(
                "INSERT INTO pages (id, title, current_snapshot_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (id, title, snapshot.id, now, now),
            )
            page = self.get(id)
            if cancelled is not None and cancelled.is_set():
                raise PublicationCancelled
        return page

    def _source_name(self, source):
        """The name a page is titled after when neither the caller, page.json, nor <title> names one."""
        if isinstance(source, ArtifactSource):
            return self.storage.get(source.id)["name"]
        if isinstance(source, FolderSource):
            return self.storage.get_folder(source.id)["name"]
        return source.name

    def replace(self, id, source, cancelled=None):
        db = self.storage.db
        with self.storage.write_blobs() as affected:
            old = self._current_snapshot(id)
            snapshot = self._create_snapshot(source, affected)
            # A replacement bundle's page.json title renames the page; otherwise it keeps its title.
            db.execute(
                """UPDATE pages SET current_snapshot_id = ?, updated_at = ?,
                   title = coalesce(?, title) WHERE id = ?""",
                (snapshot.id, _created_at(), snapshot.title, id),
            )
            self.storage.remove_snapshot(old, affected)
            page = self.get(id)
            if cancelled is not None and cancelled.is_set():
                raise PublicationCancelled
        return page

    def set_state(self, id, state):
        """Write reading-state columns. updated_at stays: it orders the library and keys the reader's frame."""
        if not state or not set(state) <= set(PAGE_STATE_COLUMNS):
            raise ValueError(f"Unknown page state: {sorted(state)}")
        with transaction(self.storage.db, write=True):
            updated = self.storage.db.execute(
                f"UPDATE pages SET {', '.join(f'{column} = ?' for column in state)} WHERE id = ?",
                (*state.values(), id),
            ).rowcount
            if not updated:
                raise PageNotFound
            return self.get(id)

    def list(self):
        return self.storage.db.execute(
            _PAGE_FACTS + " GROUP BY p.id ORDER BY p.updated_at DESC, p.id"
        ).fetchall()

    def get(self, id):
        row = self.storage.db.execute(
            _PAGE_FACTS + " WHERE p.id = ? GROUP BY p.id", (id,)
        ).fetchone()
        if row is None:
            raise PageNotFound
        return row

    def _current_snapshot(self, id):
        row = self.storage.db.execute(
            "SELECT current_snapshot_id FROM pages WHERE id = ?", (id,)
        ).fetchone()
        if row is None:
            raise PageNotFound
        return row[0]

    def delete(self, id):
        with self.storage.write_blobs() as affected:
            old = self._current_snapshot(id)
            self.storage.db.execute("DELETE FROM pages WHERE id = ?", (id,))
            self.storage.remove_snapshot(old, affected)

    def _create_snapshot(self, source, affected):
        entries = {}
        assets = []
        total = 0
        with closing(self._entries(source)) as source_entries:
            for path, directory, size, digest, stream in source_entries:
                if not _valid_path(path):
                    raise InvalidBundle("Unsafe bundle path")
                if path in entries:
                    raise InvalidBundle("Duplicate bundle path")
                entries[path] = directory
                if directory or _skip_metadata(path, directory):
                    continue
                total += size
                if len(assets) >= MAX_FILES or total > MAX_SNAPSHOT_BYTES:
                    raise InvalidBundle("Snapshot exceeds bundle limits")
                assets.append(self._stage_asset(path, size, digest, stream, affected))
        self._validate_tree(entries)
        digests = {path: digest for path, _, _, digest in assets}
        metadata = self._metadata(digests)
        with self.storage.blob_path(digests["index.html"]).open("rb") as file:
            head = file.read(MAX_MANIFEST_BYTES)
        if len(head) < MAX_MANIFEST_BYTES and not head.strip():
            raise InvalidBundle(EMPTY_INDEX)
        snapshot = Snapshot(
            uuid4().hex,
            secrets.token_urlsafe(32),
            metadata.pop("title", None),
            html_title(head),
        )
        columns = ("id", "token", "created_at", *metadata)
        self.storage.db.execute(
            f"INSERT INTO page_snapshots ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
            (snapshot.id, snapshot.token, _created_at(), *metadata.values()),
        )
        self.storage.db.executemany(
            "INSERT INTO page_assets (snapshot_id, path, mime, size, sha256) VALUES (?, ?, ?, ?, ?)",
            ((snapshot.id, *asset) for asset in assets),
        )
        return snapshot

    def _metadata(self, digests):
        """Validated page.json fields as page_snapshots columns, plus its title."""
        if MANIFEST_NAME not in digests:
            return {}
        with self.storage.blob_path(digests[MANIFEST_NAME]).open("rb") as file:
            raw = file.read(MAX_MANIFEST_BYTES + 1)
        try:
            fields = parse_manifest(raw)
        except ManifestError as exc:
            raise InvalidBundle(f"{MANIFEST_NAME}: {exc}") from None
        if "tags" in fields:
            fields["tags_json"] = json.dumps(fields.pop("tags"))
        if series := fields.pop("series", None):
            fields |= {f"series_{key}": value for key, value in series.items()}
        if cover := fields.pop("cover", None):
            if cover not in digests:
                raise InvalidBundle(
                    f"{MANIFEST_NAME}: cover {cover[:64]!r} is not in the bundle"
                )
            with self.storage.blob_path(digests[cover]).open("rb") as file:
                head = file.read(SNIFF_BYTES)
                file.seek(max(file.seek(0, 2) - TAIL_BYTES, 0))
                tail = file.read()
            expected = COVER_TYPES[PurePosixPath(cover).suffix.lower()]
            if raster_type(head) != expected:
                raise InvalidBundle(f"{MANIFEST_NAME}: cover content is not {expected}")
            if cut_off(tail, expected):
                raise InvalidBundle(
                    f"{MANIFEST_NAME}: cover does not end with its image end marker"
                    " (cut off, or data after it); export it again"
                )
            fields["cover_path"] = cover
        return fields

    def _stage_asset(self, path, size, digest, stream, affected):
        if not 0 <= size <= MAX_ASSET_BYTES:
            raise InvalidBundle("Asset exceeds size limit")
        mime = _mime(path)
        if digest is None:
            with self.storage.stage() as file:
                digest = _read_asset(stream, size, mime == "text/html", file)
                affected.add(digest)
                self.storage.install_blob(file, digest)
            return path, mime, size, digest

        blob = self.storage.blob_path(digest)
        if mime == "text/html":
            if not stat.S_ISREG(blob.stat().st_mode):
                raise InvalidBundle("Not a regular asset blob")
            with blob.open("rb") as file:
                if _read_asset(file, size, html=True) != digest:
                    raise InvalidBundle("Asset digest does not match")
        elif blob.stat().st_size != size:
            raise InvalidBundle("Asset size does not match")
        return path, mime, size, digest

    @staticmethod
    def _validate_tree(entries):
        if entries.get("index.html") is not False:
            raise InvalidBundle("A root index.html is required")
        for path in entries:
            parent = path.rpartition("/")[0]
            while parent:
                if entries.get(parent) is False:
                    raise InvalidBundle("Bundle file conflicts with a directory")
                parent = parent.rpartition("/")[0]

    def _entries(self, source):
        if isinstance(source, FolderSource):
            self.storage.get_folder(source.id)
            yield from self._folder_entries(source.id)
        elif isinstance(source, ArtifactSource):
            row = self.storage.get(source.id)
            if row is None:
                raise ArtifactNotFound
            if is_html(row["name"]):
                yield "index.html", False, row["size"], row["sha256"], None
            else:
                with self.storage.blob_path(row["sha256"]).open("rb") as file:
                    yield from self._upload_entries(row["name"], file)
        else:
            yield from self._upload_entries(source.name, source.file)

    def _folder_entries(self, folder_id, prefix=""):
        db = self.storage.db
        for row in db.execute(
            "SELECT id, name FROM folders WHERE parent_id = ? AND deleted_at IS NULL",
            (folder_id,),
        ):
            path = prefix + row["name"]
            if "/" in row["name"]:
                raise InvalidBundle("Unsafe bundle path")
            yield path, True, 0, None, None
            if not _skip_metadata(path, directory=True):
                yield from self._folder_entries(row["id"], path + "/")
        for row in db.execute(
            "SELECT name, size, sha256 FROM files WHERE folder_id = ? AND deleted_at IS NULL",
            (folder_id,),
        ):
            if "/" in row["name"]:
                raise InvalidBundle("Unsafe bundle path")
            yield prefix + row["name"], False, row["size"], row["sha256"], None

    @staticmethod
    def _upload_entries(name, file):
        size = file.seek(0, 2)
        file.seek(0)
        name = name.lower()
        if is_html(name):
            yield "index.html", False, size, None, file
            return
        if not name.endswith(".zip"):
            raise InvalidBundle("Expected HTML or ZIP")
        if size > MAX_ARCHIVE_BYTES:
            raise InvalidBundle("ZIP exceeds size limit")
        try:
            guarded = _ZipInput(file, size)
            with ZipFile(guarded) as archive:
                guarded.preflight = False
                for entry in archive.infolist():
                    # orig_filename retains NUL and backslash aliases that ZipInfo may change.
                    name = entry.orig_filename
                    directory = name.endswith("/")
                    path = name.removesuffix("/")
                    kind = stat.S_IFMT(entry.external_attr >> 16)
                    if (
                        kind not in {0, stat.S_IFDIR if directory else stat.S_IFREG}
                        or entry.flag_bits & 1
                        or entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                        or (directory and entry.file_size)
                    ):
                        raise InvalidBundle("Unsupported ZIP entry")
                    if directory or _skip_metadata(path, directory):
                        yield path, directory, entry.file_size, None, None
                    else:
                        # ZipExtFile clips output to the declared length; read one byte past it.
                        member = copy(entry)
                        member.file_size += 1
                        with archive.open(member) as stream:
                            yield path, directory, entry.file_size, None, stream
        except (
            BadZipFile,
            UnicodeError,
            EOFError,
            NotImplementedError,
            zlib.error,
        ) as exc:
            raise InvalidBundle("Invalid ZIP archive") from exc

    def page_token(self, id: str) -> str | None:
        row = self.storage.db.execute(
            """SELECT s.token FROM pages p
               JOIN page_snapshots s ON s.id = p.current_snapshot_id WHERE p.id = ?""",
            (id,),
        ).fetchone()
        return row[0] if row else None

    def preview_token(self, id: str) -> str | None:
        row = self.storage.db.execute(
            """SELECT s.token FROM artifact_previews a
               JOIN page_snapshots s ON s.id = a.snapshot_id
               JOIN files f ON f.id = a.artifact_id
               WHERE f.id = ? AND f.deleted_at IS NULL""",
            (id,),
        ).fetchone()
        return row[0] if row else None

    @contextmanager
    def open_snapshot(self, token: str, path: str = "index.html"):
        row = None
        if _TOKEN.fullmatch(token) and _valid_path(path):
            row = self.storage.db.execute(
                """SELECT a.path, a.mime, a.size, a.sha256
                   FROM page_snapshots s JOIN page_assets a ON a.snapshot_id = s.id
                   WHERE s.token = ? AND a.path = ?
                     AND NOT EXISTS (
                         SELECT 1 FROM artifact_previews p JOIN files f ON f.id = p.artifact_id
                         WHERE p.snapshot_id = s.id AND f.deleted_at IS NOT NULL
                     )""",
                (token, path),
            ).fetchone()
        with self.storage.pin_blob(row) as pinned:
            yield pinned

    @contextmanager
    def open_cover(self, id: str):
        row = self.storage.db.execute(
            """SELECT a.path, a.size, a.sha256
               FROM pages p JOIN page_snapshots s ON s.id = p.current_snapshot_id
               JOIN page_assets a ON a.snapshot_id = s.id AND a.path = s.cover_path
               WHERE p.id = ?""",
            (id,),
        ).fetchone()
        with self.storage.pin_blob(row) as pinned:
            yield pinned

    def delete_snapshot(self, id: str) -> bool:
        with self.storage.write_blobs() as affected:
            return self.storage.remove_snapshot(id, affected)
