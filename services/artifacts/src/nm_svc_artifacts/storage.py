"""Own the relationship between SQLite artifacts and content-addressed blobs."""

import heapq
import json
import logging
import os
import re
import sqlite3
import stat
from collections import Counter, deque
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count, islice
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from unicodedata import category
from uuid import uuid4

from nm_core.db import DatabaseBusy, transaction

from .page_manifest import MAX_TEXT_CHARS

_LOG = logging.getLogger(__name__)
_FILE_COLUMNS = "id, name, mime, size, sha256, created_at, folder_id"
_FOLDER_COLUMNS = "id, parent_id, name, created_at"
TRASH_DAYS = 30
# The active folder and its active descendants; already trashed subtrees keep their own batch.
_ACTIVE_TREE = """WITH RECURSIVE tree(id) AS (
    SELECT id FROM folders WHERE id = :root AND deleted_at IS NULL
    UNION ALL SELECT f.id FROM folders f JOIN tree ON f.parent_id = tree.id
    WHERE f.deleted_at IS NULL)"""
_TRASH_ENTRIES = """
    WITH owned AS (
        SELECT trash_batch_id AS batch, count(*) AS files, sum(size) AS size
        FROM files WHERE deleted_at IS NOT NULL GROUP BY trash_batch_id
    ), owned_folders AS (
        SELECT trash_batch_id AS batch, count(*) AS folders
        FROM folders WHERE deleted_at IS NOT NULL GROUP BY trash_batch_id
    ), entries AS (
        SELECT b.id, b.root_type, b.root_id, b.deleted_at,
               coalesce(fi.name, fo.name) AS name, fi.mime,
               coalesce(fi.folder_id, fo.parent_id) AS parent_id,
               coalesce(owned_folders.folders, 0) AS folders,
               coalesce(owned.files, 0) AS files, coalesce(owned.size, 0) AS size
        FROM artifact_trash_batches b
        LEFT JOIN files fi ON b.root_type = 'file' AND fi.id = b.root_id
        LEFT JOIN folders fo ON b.root_type = 'folder' AND fo.id = b.root_id
        LEFT JOIN owned ON owned.batch = b.id
        LEFT JOIN owned_folders ON owned_folders.batch = b.id
    )
    SELECT id, root_type, root_id, deleted_at, name, mime, parent_id, folders, files, size
    FROM entries"""


# Trashed folders do not reserve their name: uniqueness covers active siblings only.
_FOLDERS = """(
    id TEXT PRIMARY KEY,
    parent_id TEXT REFERENCES folders(id),
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deleted_at TEXT,
    trash_batch_id TEXT
)"""
_FOLDER_FIELDS = [
    "id",
    "parent_id",
    "name",
    "created_at",
    "deleted_at",
    "trash_batch_id",
]
_FOLDER_INDEXES = (
    """CREATE UNIQUE INDEX IF NOT EXISTS folders_root_name
       ON folders (coalesce(parent_id, ''), name) WHERE deleted_at IS NULL""",
    "CREATE INDEX IF NOT EXISTS folders_trash ON folders (deleted_at, trash_batch_id)",
    "CREATE INDEX IF NOT EXISTS folders_parent_id ON folders (parent_id)",
    "CREATE INDEX IF NOT EXISTS folders_trash_batch ON folders (trash_batch_id) WHERE trash_batch_id IS NOT NULL",
)


# The name search index of files and folders: casefold(name) of every active row, keyed by the
# row's rowid, in <table>_name, with a trigram FTS5 index over it in <table>_name_fts. Triggers
# keep both in the transaction of every name write (insert, rename, trash, restore, delete), so
# every release that registers the casefold function (all of them) keeps them in step. Startup
# rebuilds them when any part is missing: a folders rebuild drops its triggers. Search matches
# casefold(name) GLOB '*casefold(q)*': the FTS index answers 3 or more characters, a scan of
# <table>_name answers shorter ones. A VACUUM can renumber rowids (files and folders have text
# keys): drop <table>_name and restart to rebuild.
def _name_index(table: str) -> dict[str, str]:
    names, fts = f"{table}_name", f"{table}_name_fts"
    unindex = f"""INSERT INTO {fts} ({fts}, rowid, name)
        SELECT 'delete', id, name FROM {names} WHERE id = old.rowid;
        DELETE FROM {names} WHERE id = old.rowid;"""
    index = f"""INSERT INTO {names} (id, name)
        SELECT new.rowid, casefold(new.name) WHERE new.deleted_at IS NULL;
        INSERT INTO {fts} (rowid, name)
        SELECT new.rowid, casefold(new.name) WHERE new.deleted_at IS NULL;"""
    return {
        names: f"CREATE TABLE {names} (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",
        fts: f"""CREATE VIRTUAL TABLE {fts} USING fts5(name, content='{names}',
            content_rowid='id', tokenize='trigram case_sensitive 1', detail=none, columnsize=0)""",
        f"{names}_insert": f"CREATE TRIGGER {names}_insert AFTER INSERT ON {table} BEGIN {index} END",
        f"{names}_update": f"""CREATE TRIGGER {names}_update AFTER UPDATE OF name, deleted_at
            ON {table} BEGIN {unindex} {index} END""",
        f"{names}_delete": f"CREATE TRIGGER {names}_delete AFTER DELETE ON {table} BEGIN {unindex} END",
    }


_NAME_INDEXES = {table: _name_index(table) for table in ("files", "folders")}


def _ensure_name_index(db: sqlite3.Connection, table: str):
    parts = _NAME_INDEXES[table]
    found = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE name IN (SELECT value FROM json_each(?))",
            (json.dumps(list(parts)),),
        )
    }
    if found == set(parts):
        return
    names, fts = f"{table}_name", f"{table}_name_fts"
    for name in parts:
        if name.endswith(("_insert", "_update", "_delete")):
            db.execute(f"DROP TRIGGER IF EXISTS {name}")
    db.execute(f"DROP TABLE IF EXISTS {fts}")
    db.execute(f"DROP TABLE IF EXISTS {names}")
    for statement in parts.values():
        db.execute(statement)
    db.execute(
        f"""INSERT INTO {names} (id, name)
            SELECT rowid, casefold(name) FROM {table} WHERE deleted_at IS NULL"""
    )
    db.execute(f"INSERT INTO {fts} ({fts}) VALUES ('rebuild')")


# The files a page can be published from (pages.is_html or .zip), on a casefolded name (files_name):
# no character other than ASCII case folds into .html, .htm, or .zip, so this is str.lower's rule.
_PUBLISHABLE = "(name GLOB '*.html' OR name GLOB '*.htm' OR name GLOB '*.zip')"


def _glob(q: str):
    """casefold(q) as a GLOB substring pattern; [x] makes the GLOB wildcards literal."""
    escaped = re.sub(r"([*?\[])", r"[\1]", q.casefold())
    return f"*{escaped}*"


def _name_matches(table: str, q: str):
    """The source whose rows (rowid, name) match casefold(name) GLOB the returned pattern."""
    # The trigram index needs 3 characters; shorter queries scan the narrow name table.
    source = f"{table}_name_fts" if len(q.casefold()) >= 3 else f"{table}_name"
    return source, _glob(q)


PAGE_METADATA_COLUMNS = {
    "subtitle": "TEXT",
    "kind": "TEXT",
    "cover_path": "TEXT",
    "tags_json": "TEXT",
    "duration_sec": "INTEGER",
    "reading_time_min": "INTEGER",
    "author": "TEXT",
    "source_ticket": "TEXT",
    "series_slug": "TEXT",
    "series_title": "TEXT",
    "series_position": "INTEGER",
}
# A page's versions are its snapshots with page_id set; the current one has the highest number.
# No REFERENCES on page_id: the previous release deletes pages and current snapshots without knowing it.
PAGE_VERSION_COLUMNS = {
    "page_id": "TEXT",
    "version": "INTEGER",
    "note": "TEXT",
    "published_by": "TEXT",
    "page_title": "TEXT",  # The page's title while this version was current.
    "restored_from": "INTEGER",
}
# Versions kept per page, current included; a new version deletes older ones.
KEEP_VERSIONS = 20
# Reading state belongs to the page, so it survives replace; delete removes the row and its state.
# progress_json: the reader's video times and section (nm-bridge), the server's own compact JSON.
PAGE_STATE_COLUMNS = ("last_opened_at", "done_at", "progress_json")
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS files_sha256 ON files (sha256)",
    f"CREATE TABLE IF NOT EXISTS folders {_FOLDERS}",
    """CREATE TABLE IF NOT EXISTS artifact_trash_batches (
    id TEXT PRIMARY KEY,
    root_type TEXT,
    root_id TEXT,
    deleted_at TEXT
)""",
    """CREATE INDEX IF NOT EXISTS artifact_trash_batches_deleted_at
    ON artifact_trash_batches (deleted_at, id)""",
    """CREATE TABLE IF NOT EXISTS page_snapshots (
    id TEXT PRIMARY KEY,
    token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS pages (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    current_snapshot_id TEXT NOT NULL REFERENCES page_snapshots(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS pages_current_snapshot_id ON pages (current_snapshot_id)",
    """CREATE TABLE IF NOT EXISTS artifact_previews (
    artifact_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    snapshot_id TEXT NOT NULL UNIQUE REFERENCES page_snapshots(id) ON DELETE CASCADE
)""",
    """CREATE TABLE IF NOT EXISTS page_assets (
    snapshot_id TEXT NOT NULL REFERENCES page_snapshots(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, path)
)""",
    "CREATE INDEX IF NOT EXISTS page_assets_sha256 ON page_assets (sha256)",
    """CREATE VIEW IF NOT EXISTS blob_references AS
    SELECT sha256 FROM files UNION ALL SELECT sha256 FROM page_assets""",
    # Search text of each page's current snapshot; derived, so startup rebuilds what is missing.
    # No REFERENCES (FTS5 has none): the previous release deletes snapshots without knowing it.
    # FTS5 cannot add columns: a new shape is a new table name that startup fills.
    # Every query word is a prefix; the 1- and 2-character prefix index keeps short words fast.
    """CREATE VIRTUAL TABLE IF NOT EXISTS page_text USING fts5(
    snapshot_id UNINDEXED,
    at UNINDEXED,
    title, meta, body,
    tokenize = 'unicode61 remove_diacritics 2',
    prefix = '1 2'
)""",
    # Reader notes (page_notes.py). The cascade lets every release's revoke delete a page's notes;
    # a rebuild of pages must run with foreign keys off (as _rebuild_folders does), or DROP
    # TABLE pages deletes every note. version has no REFERENCES: versions are pruned, notes stay.
    """CREATE TABLE IF NOT EXISTS page_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id TEXT NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    section TEXT,
    media TEXT,
    at REAL,
    body TEXT NOT NULL,
    author TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT,
    resolved_version INTEGER
)""",
    "CREATE INDEX IF NOT EXISTS page_notes_page ON page_notes (page_id, id)",
    "CREATE INDEX IF NOT EXISTS page_notes_open ON page_notes (id) WHERE resolved_at IS NULL",
    """CREATE TABLE IF NOT EXISTS activity_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN
        ('page_published','page_updated','page_restored','page_noted')),
    object_id TEXT NOT NULL CHECK
        (length(object_id) = 32 AND object_id NOT GLOB '*[^0-9a-f]*'),
    event_title TEXT NOT NULL,
    author_name TEXT,
    author_login TEXT,
    occurred_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL
        CHECK (length(CAST(metadata_json AS BLOB)) <= 20480),
    CHECK (author_name IS NOT NULL OR author_login IS NULL)
)""",
)

MAX_ACTIVITY_METADATA_BYTES = 20_480
MAX_ACTIVITY_EVENT_TITLE_CHARS = 500
MAX_ACTIVITY_EVENT_TITLE_BYTES = 2000
MAX_ACTIVITY_AUTHOR_NAME_CHARS = 100
MAX_ACTIVITY_AUTHOR_NAME_BYTES = 400
MAX_ACTIVITY_AUTHOR_LOGIN_CHARS = 320
MAX_ACTIVITY_AUTHOR_LOGIN_BYTES = 1280
MAX_NOTE_BODY_CHARS = 4000
MAX_INT32 = 2**31 - 1
MAX_INT64 = 2**63 - 1
ACTIVITY_EVENT_KINDS = (
    "page_published",
    "page_updated",
    "page_restored",
    "page_noted",
)
_OBJECT_ID_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)
_OCCURRED_AT_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z",
    re.ASCII,
)


class InvalidActivityEvent(ValueError):
    pass


@dataclass(frozen=True)
class ActivityAuthor:
    name: str
    login: str | None = None


def validate_page_title(title: str) -> str:
    if not isinstance(title, str):
        raise TypeError("title must be a string")
    title = title.strip()
    if not 1 <= len(title) <= MAX_TEXT_CHARS["title"] or any(
        category(char) in {"Cc", "Cf", "Cs"} for char in title
    ):
        raise ValueError(
            f"Use 1–{MAX_TEXT_CHARS['title']} characters without control characters"
        )
    return title


def _validate_author_part(
    value: object,
    label: str,
    max_chars: int,
    max_bytes: int,
) -> str:
    if not isinstance(value, str):
        raise InvalidActivityEvent(f"author {label} must be a string")
    if not value.isprintable() or any(
        category(char) in {"Cc", "Cf", "Cs"} for char in value
    ):
        raise InvalidActivityEvent(
            f"author {label} must contain only printable characters"
        )
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= max_chars:
        raise InvalidActivityEvent(
            f"author {label} must be 1–{max_chars} printable characters"
        )
    if len(cleaned.encode("utf-8")) > max_bytes:
        raise InvalidActivityEvent(
            f"author {label} must be at most {max_bytes} UTF-8 bytes"
        )
    return cleaned


def normalize_activity_author(
    author: ActivityAuthor | str | None,
) -> ActivityAuthor | None:
    if author is None:
        return None
    if isinstance(author, str):
        return ActivityAuthor(
            _validate_author_part(
                author,
                "name",
                MAX_ACTIVITY_AUTHOR_NAME_CHARS,
                MAX_ACTIVITY_AUTHOR_NAME_BYTES,
            ),
            None,
        )
    if not isinstance(author, ActivityAuthor):
        raise InvalidActivityEvent("author must be an ActivityAuthor or None")
    if author.name is None:
        raise InvalidActivityEvent("author name must not be null")
    name = _validate_author_part(
        author.name,
        "name",
        MAX_ACTIVITY_AUTHOR_NAME_CHARS,
        MAX_ACTIVITY_AUTHOR_NAME_BYTES,
    )
    login = (
        None
        if author.login is None
        else _validate_author_part(
            author.login,
            "login",
            MAX_ACTIVITY_AUTHOR_LOGIN_CHARS,
            MAX_ACTIVITY_AUTHOR_LOGIN_BYTES,
        )
    )
    return ActivityAuthor(name, login)


def encode_activity_metadata(metadata: dict) -> str:
    if not isinstance(metadata, dict):
        raise InvalidActivityEvent("activity metadata must be an object")
    try:
        raw = json.dumps(
            metadata,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise InvalidActivityEvent(f"invalid activity metadata: {exc}") from None
    if len(raw) > MAX_ACTIVITY_METADATA_BYTES:
        raise InvalidActivityEvent(
            f"activity metadata exceeds {MAX_ACTIVITY_METADATA_BYTES} UTF-8 bytes"
        )
    return raw.decode("utf-8")


def _validate_note_body_stored(body: object) -> str:
    if not isinstance(body, str):
        raise InvalidActivityEvent("note body must be a string")
    if (
        not 1 <= len(body) <= MAX_NOTE_BODY_CHARS
        or body != body.strip()
        or any(
            category(char) in {"Cf", "Cs"}
            or (category(char) == "Cc" and char not in "\n\t")
            for char in body
        )
    ):
        raise InvalidActivityEvent("note body violates note contract")
    return body


def _validate_occurred_at(occurred_at: str) -> str:
    if (
        not isinstance(occurred_at, str)
        or len(occurred_at) != 27
        or not _OCCURRED_AT_RE.fullmatch(occurred_at)
    ):
        raise InvalidActivityEvent(
            "occurred_at must be a 27-character canonical UTC timestamp"
        )
    try:
        datetime.strptime(occurred_at, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError as exc:
        raise InvalidActivityEvent(f"invalid occurred_at: {exc}") from None
    return occurred_at


def _validate_activity_object_title(object_title: str) -> str:
    try:
        title = validate_page_title(object_title)
    except (TypeError, ValueError) as exc:
        raise InvalidActivityEvent(f"object_title: {exc}") from None
    if title != object_title:
        raise InvalidActivityEvent("object_title must be normalized before emit")
    return title


def _validate_activity_event_title(event_title: str) -> str:
    if (
        not 1 <= len(event_title) <= MAX_ACTIVITY_EVENT_TITLE_CHARS
        or len(event_title.encode("utf-8")) > MAX_ACTIVITY_EVENT_TITLE_BYTES
        or any(category(char) in {"Cc", "Cf", "Cs"} for char in event_title)
    ):
        raise InvalidActivityEvent("event_title violates activity wire bounds")
    return event_title


def _build_page_published(
    title: str,
    version: int,
    restored_from: int | None,
    note_id: int | None,
    body: str | None,
) -> tuple[str, dict]:
    if restored_from is not None or note_id is not None or body is not None:
        raise InvalidActivityEvent("unexpected metadata fields for page_published")
    return f"published {title}", {"version": version, "object_title": title}


def _build_page_updated(
    title: str,
    version: int,
    restored_from: int | None,
    note_id: int | None,
    body: str | None,
) -> tuple[str, dict]:
    if restored_from is not None or note_id is not None or body is not None:
        raise InvalidActivityEvent("unexpected metadata fields for page_updated")
    return f"updated {title}", {"version": version, "object_title": title}


def _build_page_restored(
    title: str,
    version: int,
    restored_from: int | None,
    note_id: int | None,
    body: str | None,
) -> tuple[str, dict]:
    if type(restored_from) is not int or not 1 <= restored_from <= MAX_INT32:
        raise InvalidActivityEvent("restored_from must be an integer from 1 to 2^31-1")
    if note_id is not None or body is not None:
        raise InvalidActivityEvent("unexpected metadata fields for page_restored")
    return f"restored {title} from version {restored_from}", {
        "version": version,
        "restored_from": restored_from,
        "object_title": title,
    }


def _build_page_noted(
    title: str,
    version: int,
    restored_from: int | None,
    note_id: int | None,
    body: str | None,
) -> tuple[str, dict]:
    if restored_from is not None:
        raise InvalidActivityEvent("unexpected restored_from for page_noted")
    if type(note_id) is not int or not 1 <= note_id <= MAX_INT64:
        raise InvalidActivityEvent("note_id must be an integer from 1 to 2^63-1")
    validated_body = _validate_note_body_stored(body)
    return f"noted {title}", {
        "version": version,
        "note_id": note_id,
        "object_title": title,
        "body": validated_body,
    }


_ACTIVITY_EVENT_BUILDERS = {
    "page_published": _build_page_published,
    "page_updated": _build_page_updated,
    "page_restored": _build_page_restored,
    "page_noted": _build_page_noted,
}


def append_activity_event(
    db: sqlite3.Connection,
    *,
    kind: str,
    object_id: str,
    object_title: str,
    author: ActivityAuthor | str | None,
    version: int,
    restored_from: int | None = None,
    note_id: int | None = None,
    body: str | None = None,
    occurred_at: str | None = None,
) -> int:
    """Validate and append one producer-owned page activity event inside the caller's transaction."""
    if not isinstance(kind, str) or kind not in _ACTIVITY_EVENT_BUILDERS:
        raise InvalidActivityEvent(f"unknown activity event kind: {kind!r}")
    if not isinstance(object_id, str) or not _OBJECT_ID_RE.fullmatch(object_id):
        raise InvalidActivityEvent("object_id must be 32 lowercase hex characters")
    title = _validate_activity_object_title(object_title)
    normalized_author = normalize_activity_author(author)
    if type(version) is not int or not 1 <= version <= MAX_INT32:
        raise InvalidActivityEvent("version must be an integer from 1 to 2^31-1")

    event_title, metadata = _ACTIVITY_EVENT_BUILDERS[kind](
        title, version, restored_from, note_id, body
    )
    event_title = _validate_activity_event_title(event_title)
    timestamp = _validate_occurred_at(
        _stamp(datetime.now(UTC)) if occurred_at is None else occurred_at
    )
    metadata_json = encode_activity_metadata(metadata)
    author_name, author_login = (
        (None, None)
        if normalized_author is None
        else (normalized_author.name, normalized_author.login)
    )
    cursor = db.execute(
        """INSERT INTO activity_events (
               kind, object_id, event_title, author_name, author_login,
               occurred_at, metadata_json
           ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            kind,
            object_id,
            event_title,
            author_name,
            author_login,
            timestamp,
            metadata_json,
        ),
    )
    return int(cursor.lastrowid)


def _activity_event_dict(row: sqlite3.Row) -> dict:
    author = (
        None
        if row["author_name"] is None
        else {"name": row["author_name"], "login": row["author_login"]}
    )
    return {
        "id": row["id"],
        "kind": row["kind"],
        "object_id": row["object_id"],
        "event_title": row["event_title"],
        "author": author,
        "occurred_at": row["occurred_at"],
        "metadata": json.loads(row["metadata_json"]),
    }


def list_activity_events(db: sqlite3.Connection, after: int, limit: int) -> dict:
    with transaction(db):
        rows = db.execute(
            """SELECT id, kind, object_id, event_title, author_name, author_login,
                      occurred_at, metadata_json
               FROM activity_events WHERE id > ? ORDER BY id ASC LIMIT ?""",
            (after, limit + 1),
        ).fetchall()
    events = [_activity_event_dict(row) for row in rows[:limit]]
    return {
        "events": events,
        "next_after": events[-1]["id"] if events else after,
        "has_more": len(rows) > limit,
    }


def get_activity_event(db: sqlite3.Connection, event_id: int) -> dict | None:
    row = db.execute(
        """SELECT id, kind, object_id, event_title, author_name, author_login,
                  occurred_at, metadata_json
           FROM activity_events WHERE id = ?""",
        (event_id,),
    ).fetchone()
    return None if row is None else _activity_event_dict(row)


def folders_rebuilt(db: sqlite3.Connection):
    """True when folders has no table UNIQUE and folders_root_name is the active-sibling index."""
    indexes = {row[1]: row for row in db.execute("PRAGMA index_list(folders)")}
    if any(row[3] == "u" for row in indexes.values()):
        return False
    if "folders_root_name" not in indexes:
        return True  # The table is new; its indexes come next.
    keys = [
        row[1] for row in db.execute("PRAGMA index_xinfo(folders_root_name)") if row[5]
    ]
    # cid -2 is the coalesce(parent_id, '') expression; the old index keyed name alone.
    return keys == [-2, 2] and indexes["folders_root_name"][4] == 1


def _rebuild_folders(db: sqlite3.Connection):
    """SQLite's 12-step rebuild, inside the caller's transaction with foreign keys off."""
    if db.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise sqlite3.OperationalError("foreign keys must be off to rebuild folders")
    found = [row[1] for row in db.execute("PRAGMA table_xinfo(folders)")]
    if found != _FOLDER_FIELDS:
        raise sqlite3.OperationalError(f"unexpected folders columns {found}")
    columns = ", ".join(["rowid", *_FOLDER_FIELDS])
    db.execute(f"CREATE TABLE folders_new {_FOLDERS}")
    db.execute(f"INSERT INTO folders_new ({columns}) SELECT {columns} FROM folders")
    db.execute("DROP TABLE folders")
    db.execute("ALTER TABLE folders_new RENAME TO folders")
    for index in _FOLDER_INDEXES:
        db.execute(index)
    problems = db.execute("PRAGMA foreign_key_check").fetchall()
    integrity = [row[0] for row in db.execute("PRAGMA integrity_check")]
    if problems or integrity != ["ok"]:
        raise sqlite3.IntegrityError(
            f"folders rebuild left {len(problems)} foreign key problems; integrity {integrity[:3]}"
        )


class FolderNotFound(Exception):
    pass


class FolderConflict(Exception):
    pass


class TrashNotFound(Exception):
    pass


class TrashConflict(Exception):
    pass


def _created_at():
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _stamp(at: datetime):
    # Fixed width, so stamps order as text (isoformat drops a zero microsecond).
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _like(q: str):
    escaped = q.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _free_name(name: str, taken: set[str]):
    if name not in taken:
        return name
    for n in count(1):
        suffix = " (restored)" if n == 1 else f" (restored {n})"
        # Keep the API's 100-character folder name rule.
        candidate = name[: 100 - len(suffix)] + suffix
        if candidate not in taken:
            return candidate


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


_UPLOAD_NAME = re.compile(r"\.upload-(?:[0-9a-f]{32}-)?[a-z0-9_]{8}")
_SHARD_NAME = re.compile(r"[0-9a-f]{2}")
_HASH_NAME = re.compile(r"[0-9a-fA-F]{64}")


def _classify_blob(
    root: Path,
    prefix: str,
    blob: os.DirEntry[str],
    canonical_shard: bool,
    target: set[str],
    aliases: set[str],
) -> None:
    """Classify one shard entry into deletable blobs (target) or readable aliases."""
    sha = blob.name.lower()
    if not sha.startswith(prefix) or not _HASH_NAME.fullmatch(blob.name):
        return
    if canonical_shard and blob.name == sha:
        if blob.is_file(follow_symlinks=False):
            target.add(sha)
            return
        if not blob.is_symlink():
            return
    # A symlink or a case alias can satisfy a reference but is not deletable.
    if (root / prefix / sha).is_file():
        aliases.add(sha)


def _scan_shard(
    root: Path,
    shard: os.DirEntry[str],
    prefix: str,
    physical: set[str],
    aliases: set[str],
    stop: Event,
) -> None:
    """Admit one shard directory entry and classify its blob candidates."""
    canonical_shard = shard.name == prefix
    real_shard = canonical_shard and shard.is_dir(follow_symlinks=False)
    if not real_shard and not Path(shard.path).is_dir():
        return
    if not canonical_shard and not (root / prefix).is_dir():
        return
    try:
        entries = os.scandir(shard.path)
    except FileNotFoundError:
        # A failed install can remove a newly created shard during the scan.
        return
    except PermissionError:
        if real_shard:
            raise
        return
    target = physical if real_shard else aliases
    with entries:
        for blob in entries:
            if stop.is_set():
                return
            _classify_blob(root, prefix, blob, canonical_shard, target, aliases)


_BlobScan = tuple[set[str], set[str], list[Path]]


def _scan_blobs(root: Path, upload_prefix: str, stop: Event) -> _BlobScan:
    """List deletable blobs, other readable hashes, and abandoned upload paths."""
    physical: set[str] = set()
    aliases: set[str] = set()
    uploads: list[Path] = []
    with os.scandir(root) as shards:
        for shard in shards:
            if stop.is_set():
                break
            if (
                _UPLOAD_NAME.fullmatch(shard.name)
                and not shard.name.startswith(upload_prefix)
                and shard.is_file(follow_symlinks=False)
            ):
                uploads.append(Path(shard.path))
                continue
            prefix = shard.name.lower()
            if _SHARD_NAME.fullmatch(prefix):
                _scan_shard(root, shard, prefix, physical, aliases, stop)
    return physical, aliases, uploads


class Storage:
    # The same storage thread owns SQLite, publication, and reader bookkeeping.
    def __init__(self, db: sqlite3.Connection, root: Path):
        self.db = db
        self.root = root
        self._readers = Counter()
        self._retired = set()
        self._recovery_rollbacks: set[str] | None = set()
        # Recovery can select only stages from a previous lifetime, even if the
        # clock changes or readdir sees a stage mid-upload.
        self._upload_prefix = f".upload-{uuid4().hex}-"
        _make_root(root)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.create_function("casefold", 1, str.casefold, deterministic=True)
        # The folders rebuild drops a parent table; foreign keys can only change outside a transaction.
        db.execute("PRAGMA foreign_keys=OFF")
        with transaction(db, write=True):
            # One statement at a time: executescript would commit the open transaction.
            for statement in _SCHEMA:
                db.execute(statement)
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
            # Nullable page.json metadata travels with its snapshot, so replace swaps it atomically.
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(page_snapshots)")
            }
            for column, type_ in (PAGE_METADATA_COLUMNS | PAGE_VERSION_COLUMNS).items():
                if column not in columns:
                    db.execute(
                        f"ALTER TABLE page_snapshots ADD COLUMN {column} {type_}"
                    )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(pages)")}
            for column in PAGE_STATE_COLUMNS:
                if column not in columns:
                    db.execute(f"ALTER TABLE pages ADD COLUMN {column} TEXT")
            # The highest version number the page ever had, so a number is never reused.
            if "last_version" not in columns:
                db.execute("ALTER TABLE pages ADD COLUMN last_version INTEGER")
            db.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS page_snapshots_page_version
                   ON page_snapshots (page_id, version) WHERE page_id IS NOT NULL"""
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS files_trash ON files (deleted_at, trash_batch_id)"
            )
            # Restore and purge look rows up by batch; files_trash leads with deleted_at.
            db.execute(
                "CREATE INDEX IF NOT EXISTS files_trash_batch ON files (trash_batch_id) WHERE trash_batch_id IS NOT NULL"
            )
            if not folders_rebuilt(db):
                _rebuild_folders(db)
            for index in _FOLDER_INDEXES:
                db.execute(index)
            for table in _NAME_INDEXES:
                _ensure_name_index(db, table)
        db.execute("PRAGMA foreign_keys=ON")

    def blob_path(self, sha: str) -> Path:
        return self.root / sha[:2] / sha

    def scan_recovery(self, stop: Event) -> _BlobScan:
        """Filesystem only; run off the storage thread."""
        return _scan_blobs(self.root, self._upload_prefix, stop)

    def recover(self, scan: _BlobScan | None, stop: Event):
        rolled_back = self._recovery_rollbacks or set()
        self._recovery_rollbacks = None
        if scan is None or stop.is_set():
            return
        # Read after the walk. Publication installs bytes and commits their references
        # in one storage-worker call, so this pass cannot observe the gap between them.
        referenced = {
            row[0]
            for row in self.db.execute("SELECT DISTINCT sha256 FROM blob_references")
        }
        physical, aliases, uploads = scan
        # A scan hit can be transient if a repair was rolled back before this job.
        candidates = (referenced - physical - aliases) | (rolled_back & referenced)
        missing = self._missing_blob_paths(candidates, stop)
        if missing:
            self._report_missing_blobs(missing, stop)

        for upload in uploads:
            if stop.is_set():
                return
            _unlink_best_effort(upload)
        for sha in physical - referenced:
            if stop.is_set():
                return
            self._retire_unreferenced(sha)

    def _missing_blob_paths(self, candidates: set[str], stop: Event) -> set[str]:
        # A publication may have committed after we visited its shard. Only stat
        # apparent misses and scan hits invalidated by a rollback.
        missing = set()
        for sha in candidates:
            if stop.is_set():
                break
            if not self.blob_path(sha).is_file():
                missing.add(sha)
        return missing

    def _report_missing_blobs(self, missing: set[str], stop: Event):
        for row in self.db.execute("SELECT id, sha256 FROM files"):
            if stop.is_set():
                return
            sha = row["sha256"]
            if sha in missing:
                _LOG.error("Missing blob %s for artifact %s", sha, row["id"])
        for row in self.db.execute(
            "SELECT sha256, min(snapshot_id) AS snapshot_id FROM page_assets GROUP BY sha256"
        ):
            if stop.is_set():
                return
            if row["sha256"] in missing:
                _LOG.error(
                    "Missing blob %s for page snapshot %s",
                    row["sha256"],
                    row["snapshot_id"],
                )

    @contextmanager
    def stage(self):
        temp = None
        try:
            with NamedTemporaryFile(
                dir=self.root, prefix=self._upload_prefix, delete=False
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
        try:
            with transaction(self.db, write=True):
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
                if self._recovery_rollbacks is not None:
                    self._recovery_rollbacks.add(sha)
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

    def _folder_paths(self, ids: set[str | None]) -> dict[str | None, list[dict]]:
        """The crumbs from the top down to each active folder, from one walk up the tree."""
        # UNION reads each ancestor once, however many of the folders share it.
        # CROSS JOIN keeps the walk outer: else the planner can scan every folder.
        rows = self.db.execute(
            """WITH RECURSIVE up(id) AS (
                   SELECT value FROM json_each(?)
                   UNION
                   SELECT f.parent_id FROM folders f JOIN up ON f.id = up.id
                   WHERE f.deleted_at IS NULL AND f.parent_id IS NOT NULL)
               SELECT f.id, f.parent_id, f.name FROM up CROSS JOIN folders f ON f.id = up.id
               WHERE f.deleted_at IS NULL""",
            (json.dumps([id for id in ids if id is not None]),),
        )
        active = {row["id"]: (row["parent_id"], row["name"]) for row in rows}
        paths: dict[str | None, list[dict]] = {None: []}
        for id in active:
            chain = []
            while id not in paths and id in active:
                chain.append(id)
                id = active[id][0]
            # An inactive ancestor ends the path, as the walk up stops there.
            path = paths.get(id, [])
            for id in reversed(chain):
                path = paths[id] = [*path, {"id": id, "name": active[id][1]}]
        return paths

    def _folder_path(self, id: str | None):
        path = self._folder_paths({id}).get(id)
        if path is None:
            raise FolderNotFound
        return path

    @contextmanager
    def _unique_folder_write(self):
        try:
            with transaction(self.db, write=True):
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

    def _list_folders(
        self,
        q: str,
        folder_id: str | None,
        everywhere: bool,
        exclude: str | None,
        publishable: bool,
    ) -> list[dict]:
        if not q:
            if everywhere:
                return []
            return [
                dict(row)
                for row in self.db.execute(
                    f"SELECT {_FOLDER_COLUMNS} FROM folders WHERE parent_id IS ? AND deleted_at IS NULL ORDER BY casefold(name), name",
                    (folder_id,),
                )
            ]
        if publishable:
            return []
        if everywhere:
            source, pattern = _name_matches("folders", q)
            clauses, params = ["n.name GLOB ?"], [pattern]
        else:
            source = "folders_name"
            clauses = ["f.parent_id IS ?", "casefold(f.name) LIKE ? ESCAPE '\\'"]
            params = [folder_id, _like(q)]
        if exclude is not None:
            clauses.append(
                "f.id NOT IN (WITH RECURSIVE tree(id) AS ("
                "SELECT ? UNION ALL SELECT f.id FROM folders f JOIN tree ON f.parent_id = tree.id"
                ") SELECT id FROM tree)"
            )
            params.append(exclude)
        where = "WHERE " + " AND ".join(clauses)
        # The name tables hold only active rows, with casefold(name) to sort by.
        return [
            dict(row)
            for row in self.db.execute(
                f"""SELECT f.id, f.parent_id, f.name, f.created_at
                    FROM {source} n JOIN folders f ON f.rowid = n.rowid {where}
                    ORDER BY n.name, f.name""",
                params,
            )
        ]

    def _search_files(
        self,
        q: str,
        limit: int,
        offset: int,
        exclude: str | None,
        publishable: bool,
        include_total: bool,
    ):
        """Search every folder on the name index alone: files_name holds only active rows."""
        source, pattern = _name_matches("files", q)
        clauses, params = [], []
        if q:
            clauses.append("name GLOB ?")
            params.append(pattern)
        if publishable:
            clauses.append(_PUBLISHABLE)
        if exclude is not None:
            clauses.append(
                "rowid NOT IN (SELECT rowid FROM files WHERE folder_id IN (WITH RECURSIVE tree(id) AS ("
                "SELECT ? UNION ALL SELECT f.id FROM folders f JOIN tree ON f.parent_id = tree.id"
                ") SELECT id FROM tree))"
            )
            params.append(exclude)
        matches = f"SELECT rowid FROM {source} WHERE " + " AND ".join(clauses)
        total = None
        if include_total:
            total = self.db.execute(
                f"SELECT count(*) FROM ({matches})", params
            ).fetchone()[0]
            offset = min(offset, total)
        rows = [
            dict(row)
            for row in self.db.execute(
                f"""SELECT {_FILE_COLUMNS} FROM files WHERE rowid IN (
                        {matches} ORDER BY rowid DESC LIMIT ? OFFSET ?)
                    ORDER BY rowid DESC""",
                (*params, limit, offset),
            )
        ]
        return rows, total

    def _folder_walk(self, first: str, params: tuple, skip: str | None):
        """Folder ids breadth first from the first query, then their subfolders, skipping skip's subtree.

        Each query is read one row per step, so a stopped walk has read only the rows it yielded.
        """
        queue = deque()
        with closing(self.db.execute(first, params)) as rows:
            for (folder_id,) in rows:
                yield folder_id
                queue.append(folder_id)
        while queue:
            with closing(
                self.db.execute(
                    "SELECT id FROM folders WHERE parent_id = ? AND id IS NOT ?",
                    (queue.popleft(), skip),
                )
            ) as rows:
                for (folder_id,) in rows:
                    yield folder_id
                    queue.append(folder_id)

    def _folders_outside(self, exclude: str) -> list[str | None] | None:
        """The folder ids outside exclude's tree (None: the root), or None when the tree is the smaller side.

        Walks the tree and the outside forest in step and stops once one side is known to be the
        smaller one, so the cost is about twice the smaller side. A leaf ends after one empty read.
        """
        # Trashed folders count too: the scan in _list_files does not filter them either.
        inside = self._folder_walk(
            "SELECT id FROM folders WHERE parent_id = ?", (exclude,), None
        )
        around = self._folder_walk(
            "SELECT id FROM folders WHERE parent_id IS NULL AND id != ?",
            (exclude,),
            exclude,
        )
        with closing(inside), closing(around):
            tree = 1  # the excluded folder itself
            outside: list[str | None] = [None]  # the root bucket is one more walk
            tree_done = outside_done = False
            # The tree is the smaller side when len(outside) >= tree.
            while not (tree_done and outside_done):
                if tree_done and len(outside) >= tree:
                    return None
                if outside_done and tree > len(outside):
                    return outside
                if not tree_done and (outside_done or tree <= len(outside)):
                    if next(inside, None) is None:
                        tree_done = True
                    else:
                        tree += 1
                else:
                    folder_id = next(around, None)
                    if folder_id is None:
                        outside_done = True
                    else:
                        outside.append(folder_id)
            return None if len(outside) >= tree else outside

    def _merge_folders(
        self,
        folders: list[str | None],
        limit: int,
        offset: int,
        include_total: bool,
    ):
        """Newest files across a few folders: merge each folder's files_folder_id walk, reading about offset + limit rows."""
        total = None
        if include_total:
            total = sum(
                self.db.execute(
                    "SELECT count(*) FROM files WHERE folder_id IS ? AND deleted_at IS NULL",
                    (folder_id,),
                ).fetchone()[0]
                for folder_id in folders
            )
            offset = min(offset, total)
        with ExitStack() as stack:
            # Each cursor closes on the way out, even when a later one fails to open.
            cursors = [
                stack.enter_context(
                    closing(
                        self.db.execute(
                            f"SELECT rowid AS _rowid, {_FILE_COLUMNS} FROM files INDEXED BY files_folder_id"
                            " WHERE folder_id IS ? AND deleted_at IS NULL ORDER BY rowid DESC",
                            (folder_id,),
                        )
                    )
                )
                for folder_id in folders
            ]
            merged = heapq.merge(*cursors, key=lambda row: -row["_rowid"])
            # Skip and take apart: offset + limit can pass sys.maxsize, which islice refuses.
            rows = [dict(row) for row in islice(islice(merged, offset, None), limit)]
        for row in rows:
            del row["_rowid"]
        return rows, total

    def _list_files(
        self,
        q: str,
        limit: int,
        offset: int,
        folder_id: str | None,
        scoped: bool,
        exclude: str | None,
        publishable: bool,
        include_total: bool,
    ):
        """Every file, or one folder's files with its search and publishable filters; _search_files searches everywhere."""
        if not scoped and exclude is not None and not q and not publishable:
            outside = self._folders_outside(exclude)
            if outside is not None:
                return self._merge_folders(outside, limit, offset, include_total)
        clauses, params = ["deleted_at IS NULL"], []
        if scoped:
            clauses.append("folder_id IS ?")
            params.append(folder_id)
        if exclude is not None:
            clauses.append(
                "(folder_id IS NULL OR folder_id NOT IN (WITH RECURSIVE tree(id) AS ("
                "SELECT ? UNION ALL SELECT f.id FROM folders f JOIN tree ON f.parent_id = tree.id"
                ") SELECT id FROM tree))"
            )
            params.append(exclude)
        if q:
            clauses.append("casefold(name) LIKE ? ESCAPE '\\'")
            params.append(_like(q))
        if publishable:
            clauses.append(
                f"rowid IN (SELECT rowid FROM files_name WHERE {_PUBLISHABLE})"
            )
        where = "WHERE " + " AND ".join(clauses)
        total = None
        if include_total:
            total = self.db.execute(
                f"SELECT count(*) FROM files {where}", params
            ).fetchone()[0]
            offset = min(offset, total)
        # Walk unscoped pages backwards in rowid order and stop at LIMIT. The
        # uncorrelated exclude subquery builds one membership set per query.
        source = "files" if scoped else "files NOT INDEXED"
        rows = [
            dict(row)
            for row in self.db.execute(
                f"SELECT {_FILE_COLUMNS} FROM {source} {where} ORDER BY rowid DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
        ]
        return rows, total

    def list(
        self,
        q: str,
        limit: int,
        offset: int,
        folder: str | None,
        everywhere: bool,
        exclude: str | None,
        publishable: bool,
        include_total: bool = True,
    ):
        folder_id = folder or None
        path = self._folder_path(folder_id)
        if exclude is not None:
            self.get_folder(exclude)
        if "\0" in q:
            return [], 0 if include_total else None, [], path
        folders = self._list_folders(q, folder_id, everywhere, exclude, publishable)
        # An omitted folder keeps the flat feed used by activity and older clients.
        scoped = folder is not None and not everywhere
        # SQLite binds OFFSET as a signed 64-bit integer. Larger offsets are
        # past the end even when we don't run the count.
        offset = min(offset, (1 << 63) - 1)
        if not scoped and (q or publishable):
            rows, total = self._search_files(
                q, limit, offset, exclude, publishable, include_total
            )
        else:
            rows, total = self._list_files(
                q, limit, offset, folder_id, scoped, exclude, publishable, include_total
            )
        if everywhere:
            paths = self._folder_paths(
                {folder_id}
                | {row["parent_id"] for row in folders}
                | {row["folder_id"] for row in rows}
            )
            for row in folders:
                row["folder_path"] = paths[row["parent_id"]]
            for row in rows:
                row["folder_path"] = paths[row["folder_id"]]
        return rows, total, folders, path

    def move_file(self, id: str, folder_id: str | None):
        self.get_folder(folder_id)
        with transaction(self.db, write=True):
            return self.db.execute(
                f"UPDATE files SET folder_id = ? WHERE id = ? AND deleted_at IS NULL RETURNING {_FILE_COLUMNS}",
                (folder_id, id),
            ).fetchone()

    def get(self, id: str):
        return self.db.execute(
            f"SELECT {_FILE_COLUMNS} FROM files WHERE id = ? AND deleted_at IS NULL",
            (id,),
        ).fetchone()

    def trash_file(self, id: str):
        with transaction(self.db, write=True):
            if self.get(id) is None:
                return None
            batch = self._new_batch("file", id)
            self.db.execute(
                "UPDATE files SET deleted_at = :at, trash_batch_id = :id WHERE id = :root",
                batch,
            )
        return self.trash_entry(batch["id"])

    def trash_folder(self, id: str):
        with transaction(self.db, write=True):
            self.get_folder(id)
            batch = self._new_batch("folder", id)
            # Files first: the tree walks only folders that are still active.
            self.db.execute(
                f"""{_ACTIVE_TREE} UPDATE files SET deleted_at = :at, trash_batch_id = :id
                    WHERE deleted_at IS NULL AND folder_id IN tree""",
                batch,
            )
            self.db.execute(
                f"""{_ACTIVE_TREE} UPDATE folders SET deleted_at = :at, trash_batch_id = :id
                    WHERE id IN tree""",
                batch,
            )
        return self.trash_entry(batch["id"])

    def _new_batch(self, root_type: str, root_id: str):
        batch = {
            "id": uuid4().hex,
            "type": root_type,
            "root": root_id,
            "at": _stamp(datetime.now(UTC)),
        }
        self.db.execute(
            """INSERT INTO artifact_trash_batches (id, root_type, root_id, deleted_at)
               VALUES (:id, :type, :root, :at)""",
            batch,
        )
        return batch

    def _entry(self, row):
        entry = dict(row)
        # The original location, including folders that are in Trash themselves.
        path, id = [], entry.pop("parent_id")
        while id is not None:
            folder = self.db.execute(
                "SELECT parent_id, name FROM folders WHERE id = ?", (id,)
            ).fetchone()
            path.append({"id": id, "name": folder["name"]})
            id = folder["parent_id"]
        entry["path"] = path[::-1]
        return entry

    def trash_entry(self, id: str):
        row = self.db.execute(_TRASH_ENTRIES + " WHERE id = ?", (id,)).fetchone()
        if row is None:
            raise TrashNotFound
        return self._entry(row)

    def trash(self, q: str, limit: int, offset: int):
        if "\0" in q:
            return [], 0
        where, params = "", []
        if q:
            where, params = " WHERE casefold(name) LIKE ? ESCAPE '\\'", [_like(q)]
        total = self.db.execute(
            f"SELECT count(*) FROM ({_TRASH_ENTRIES}{where})", params
        ).fetchone()[0]
        rows = self.db.execute(
            f"{_TRASH_ENTRIES}{where} ORDER BY deleted_at DESC, id LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return [self._entry(row) for row in rows], total

    def _active_or_root(self, folder_id: str | None):
        try:
            self.get_folder(folder_id)
            return folder_id
        except FolderNotFound:
            return None

    def restore(self, id: str):
        """Clear only this batch's rows; earlier batches inside it stay in Trash."""
        with transaction(self.db, write=True):
            batch = self.db.execute(
                "SELECT root_type, root_id FROM artifact_trash_batches WHERE id = ?",
                (id,),
            ).fetchone()
            if batch is None:
                raise TrashNotFound
            root_type, root = batch
            renamed_from = None
            if root_type == "file":
                row = self.db.execute(
                    "SELECT name, folder_id FROM files WHERE id = ?", (root,)
                ).fetchone()
                name, parent = row["name"], self._active_or_root(row["folder_id"])
                self.db.execute(
                    "UPDATE files SET folder_id = ? WHERE id = ?", (parent, root)
                )
            else:
                row = self.db.execute(
                    "SELECT name, parent_id FROM folders WHERE id = ?", (root,)
                ).fetchone()
                parent = self._active_or_root(row["parent_id"])
                taken = {
                    other[0]
                    for other in self.db.execute(
                        "SELECT name FROM folders WHERE parent_id IS ? AND id != ? AND deleted_at IS NULL",
                        (parent, root),
                    )
                }
                name = _free_name(row["name"], taken)
                if name != row["name"]:
                    renamed_from = row["name"]
                self.db.execute(
                    "UPDATE folders SET parent_id = ?, name = ? WHERE id = ?",
                    (parent, name, root),
                )
            for table in ("files", "folders"):
                self.db.execute(
                    f"UPDATE {table} SET deleted_at = NULL, trash_batch_id = NULL WHERE trash_batch_id = ?",
                    (id,),
                )
            self.db.execute("DELETE FROM artifact_trash_batches WHERE id = ?", (id,))
            return {
                "root_type": root_type,
                "id": root,
                "name": name,
                "renamed_from": renamed_from,
                "parent_id": parent,
                "path": self._folder_path(parent),
            }

    def purge(self, id: str):
        """Delete one batch's rows; blobs go only when nothing else references them."""
        with self.write_blobs() as affected:
            if not self.db.execute(
                "SELECT 1 FROM artifact_trash_batches WHERE id = ?", (id,)
            ).fetchone():
                raise TrashNotFound
            if self.db.execute(
                """SELECT 1 FROM folders p JOIN folders f ON f.parent_id = p.id
                   WHERE p.trash_batch_id = :id AND f.trash_batch_id IS NOT :id
                   UNION ALL
                   SELECT 1 FROM folders p JOIN files f ON f.folder_id = p.id
                   WHERE p.trash_batch_id = :id AND f.trash_batch_id IS NOT :id""",
                {"id": id},
            ).fetchone():
                raise TrashConflict("Items deleted earlier are inside it")
            previews = [
                row[0]
                for row in self.db.execute(
                    """SELECT p.snapshot_id FROM artifact_previews p
                       JOIN files f ON f.id = p.artifact_id WHERE f.trash_batch_id = ?
                         AND NOT EXISTS (
                             SELECT 1 FROM pages WHERE current_snapshot_id = p.snapshot_id
                         )""",
                    (id,),
                )
            ]
            affected.update(
                row[0]
                for row in self.db.execute(
                    "SELECT sha256 FROM files WHERE trash_batch_id = ?", (id,)
                )
            )
            self.db.execute("DELETE FROM files WHERE trash_batch_id = ?", (id,))
            for snapshot in previews:
                self.remove_snapshot(snapshot, affected)
            self.db.execute("DELETE FROM folders WHERE trash_batch_id = ?", (id,))
            self.db.execute("DELETE FROM artifact_trash_batches WHERE id = ?", (id,))

    def purge_trash(self, now: datetime | None = None):
        """Purge batches past the trash window, oldest first, 100 per read."""
        cutoff = _stamp((now or datetime.now(UTC)) - timedelta(days=TRASH_DAYS))
        purged = failed = 0
        after = ("", "")
        # A nested batch predates its ancestor, so oldest-first purges children first.
        while due := self.db.execute(
            """SELECT deleted_at, id FROM artifact_trash_batches
               WHERE deleted_at <= ? AND (deleted_at, id) > (?, ?)
               ORDER BY deleted_at, id LIMIT 100""",
            (cutoff, *after),
        ).fetchall():
            after = tuple(due[-1])
            for _, id in due:
                try:
                    self.purge(id)
                    purged += 1
                except TrashConflict, DatabaseBusy, sqlite3.Error:
                    failed += 1
                    _LOG.exception("Cannot purge trash batch %s", id)
        _LOG.info("Purged %d trash batches; %d failed", purged, failed)
        return {"purged": purged, "failed": failed}

    def remove_snapshot(self, id: str, affected: set[str]) -> bool:
        affected.update(
            row[0]
            for row in self.db.execute(
                "SELECT sha256 FROM page_assets WHERE snapshot_id = ?", (id,)
            )
        )
        removed = self.db.execute(
            "DELETE FROM page_snapshots WHERE id = ? RETURNING page_id", (id,)
        ).fetchall()
        if removed and removed[0]["page_id"]:  # previews have no search text
            # shortcut: snapshot_id is UNINDEXED, so this scans page_text; index it if deletes get slow.
            self.db.execute("DELETE FROM page_text WHERE snapshot_id = ?", (id,))
        return bool(removed)

    def prune_versions(self, page_id: str, affected: set[str]):
        """Remove the page's versions past the newest KEEP_VERSIONS; never its current one."""
        for (id,) in self.db.execute(
            """SELECT s.id FROM page_snapshots s WHERE s.page_id = :page
                 AND s.id != (SELECT current_snapshot_id FROM pages WHERE id = :page)
               ORDER BY s.version DESC LIMIT -1 OFFSET :keep""",
            {"page": page_id, "keep": KEEP_VERSIONS - 1},
        ).fetchall():
            self.remove_snapshot(id, affected)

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
