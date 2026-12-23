"""SQLite persistence, exact v1 schema verification, and read/write operations for timeline."""

import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from nm_core import runs
from nm_core.db import connect, connect_file, transaction

from .model import (
    ACTIVITY_EVENT_KIND_POST_CREATED,
    DEFAULT_EVENT_LIMIT,
    DEFAULT_POST_LIMIT,
    MAX_ACTIVITY_EVENT_TITLE_BYTES,
    MAX_ACTIVITY_EVENT_TITLE_CHARS,
    MAX_ACTIVITY_METADATA_BYTES,
    MAX_EVENT_LIMIT,
    MAX_INTEGER,
    MAX_POST_LIMIT,
    MAX_PROFILES,
    MAX_REPLIES,
    ActivityEventAuthorResponse,
    ActivityEventPageResponse,
    ActivityEventResponse,
    Author,
    PostCreatedMetadataResponse,
    PostCreateRequest,
    PostDetailResponse,
    PostMediaResponse,
    PostPageResponse,
    PostResponse,
    ProfileListResponse,
    ProfileResponse,
    ProfileSummary,
    ProfileUpsertRequest,
    ReplySummaryResponse,
    SchemaError,
    TimelineError,
    artifact_raw_url,
    decode_post_cursor,
    encode_post_cursor,
    validate_activity_author,
    validate_handle,
    validate_occurred_at,
    validate_post_id,
)

V1_SCHEMA = """
CREATE TABLE profiles (
  handle TEXT PRIMARY KEY
    CHECK (length(handle) BETWEEN 1 AND 30 AND handle NOT GLOB '*[^a-z0-9_]*'),
  display_name TEXT NOT NULL
    CHECK (length(display_name) BETWEEN 1 AND 80),
  bio TEXT NOT NULL DEFAULT ''
    CHECK (length(bio) <= 160),
  avatar_artifact_id TEXT
    CHECK (
      avatar_artifact_id IS NULL
      OR (length(avatar_artifact_id) = 32 AND avatar_artifact_id NOT GLOB '*[^0-9a-f]*')
    ),
  version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_login TEXT,
  updated_by TEXT NOT NULL,
  updated_login TEXT
);
CREATE TABLE posts (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE
    CHECK (length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
  profile_handle TEXT NOT NULL REFERENCES profiles(handle),
  body TEXT NOT NULL
    CHECK (length(body) BETWEEN 1 AND 280),
  reply_to_id TEXT REFERENCES posts(id)
    CHECK (reply_to_id IS NULL OR reply_to_id != id),
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_login TEXT
);
CREATE INDEX posts_seq_desc ON posts(seq DESC);
CREATE INDEX posts_profile_seq_desc ON posts(profile_handle, seq DESC);
CREATE INDEX posts_reply_to_seq_asc ON posts(reply_to_id, seq ASC);
CREATE TABLE post_links (
  post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  position INTEGER NOT NULL CHECK (position BETWEEN 0 AND 3),
  url TEXT NOT NULL CHECK (length(url) BETWEEN 1 AND 2048),
  PRIMARY KEY (post_id, position),
  UNIQUE (post_id, url)
);
CREATE TABLE post_media (
  post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  position INTEGER NOT NULL CHECK (position BETWEEN 0 AND 3),
  artifact_id TEXT NOT NULL
    CHECK (length(artifact_id) = 32 AND artifact_id NOT GLOB '*[^0-9a-f]*'),
  alt_text TEXT NOT NULL
    CHECK (length(alt_text) BETWEEN 1 AND 500),
  PRIMARY KEY (post_id, position),
  UNIQUE (post_id, artifact_id)
);
CREATE TABLE activity_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('post_created')),
  object_id TEXT NOT NULL
    CHECK (length(object_id) = 32 AND object_id NOT GLOB '*[^0-9a-f]*'),
  event_title TEXT NOT NULL,
  author_name TEXT NOT NULL,
  author_login TEXT,
  occurred_at TEXT NOT NULL,
  metadata_json TEXT NOT NULL
    CHECK (length(CAST(metadata_json AS BLOB)) <= 20480)
);
"""

_POST_SELECT = """
SELECT
  p.seq,
  p.id,
  p.body,
  p.reply_to_id,
  p.created_at,
  pr.handle AS profile_handle,
  pr.display_name AS profile_display_name,
  pr.avatar_artifact_id AS profile_avatar_artifact_id,
  parent.id AS parent_id,
  parent.body AS parent_body,
  parent.created_at AS parent_created_at,
  ppr.handle AS parent_profile_handle,
  ppr.display_name AS parent_profile_display_name,
  ppr.avatar_artifact_id AS parent_profile_avatar_artifact_id
FROM posts p
JOIN profiles pr ON pr.handle = p.profile_handle
LEFT JOIN posts parent ON parent.id = p.reply_to_id
LEFT JOIN profiles ppr ON ppr.handle = parent.profile_handle
"""


def _connection(
    database: Path | None = None, *, read_only: bool = False
) -> sqlite3.Connection:
    if database is None:
        return connect("timeline")
    return connect_file(database, read_only=read_only)


@contextmanager
def _transaction(*, write: bool = False) -> Iterator[sqlite3.Connection]:
    with closing(_connection()) as db, transaction(db, write=write):
        yield db


def _now(previous: str | None = None) -> str:
    value = datetime.now(UTC)
    if previous is not None:
        value = max(value, datetime.fromisoformat(previous) + timedelta(microseconds=1))
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _run_schema(db: sqlite3.Connection, schema: str) -> None:
    for statement in schema.split(";"):
        if statement.strip():
            db.execute(statement)


def _schema(db: sqlite3.Connection) -> set[tuple[str, str, str, str | None]]:
    return {
        (kind, name, table, re.sub(r'"(\w+)"', r"\1", sql) if sql else None)
        for kind, name, table, sql in db.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema "
            "WHERE name NOT GLOB 'sqlite_*'"
        )
        # nm_core scheduler receipts live in every service db; they are not timeline schema.
        if name not in runs.SCHEMA_OBJECTS
    }


@lru_cache(maxsize=1)
def _expected_v1_schema() -> frozenset[tuple[str, str, str, str | None]]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA foreign_keys = ON")
        _run_schema(db, V1_SCHEMA)
        return frozenset(_schema(db))


def _verify_integrity(db: sqlite3.Connection) -> None:
    if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
        raise SchemaError("timeline database failed integrity check.")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SchemaError("timeline database failed foreign key check.")


def initialize(*, database: Path | None = None) -> None:
    """Create the exact v1 schema on an empty DB or verify an existing v1 DB, failing closed otherwise."""
    expected = _expected_v1_schema()
    with closing(_connection(database)) as db:
        with transaction(db):
            schema = _schema(db)
            if schema == expected:
                _verify_integrity(db)
                return
            if schema:
                raise SchemaError("unrecognized timeline database schema.")
        with transaction(db, write=True):
            schema = _schema(db)
            if schema == expected:
                _verify_integrity(db)
                return
            if schema:
                raise SchemaError("unrecognized timeline database schema.")
            _run_schema(db, V1_SCHEMA)
            if _schema(db) != expected:
                raise SchemaError(
                    "installed timeline database schema did not match v1."
                )
            _verify_integrity(db)


def _avatar_url(artifact_id: str | None) -> str | None:
    return artifact_raw_url(artifact_id) if artifact_id is not None else None


def _profile_response(row: sqlite3.Row) -> ProfileResponse:
    avatar_id = row["avatar_artifact_id"]
    return ProfileResponse(
        handle=row["handle"],
        display_name=row["display_name"],
        bio=row["bio"],
        avatar_artifact_id=avatar_id,
        avatar_url=_avatar_url(avatar_id),
        version=row["version"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _links_for(db: sqlite3.Connection, post_ids: Sequence[str]) -> dict[str, list[str]]:
    links: dict[str, list[str]] = {}
    if not post_ids:
        return links
    placeholders = ",".join("?" for _ in post_ids)
    rows = db.execute(
        f"SELECT post_id, url FROM post_links WHERE post_id IN ({placeholders}) "
        "ORDER BY post_id, position ASC",
        tuple(post_ids),
    )
    for row in rows:
        links.setdefault(row["post_id"], []).append(row["url"])
    return links


def _media_for(
    db: sqlite3.Connection, post_ids: Sequence[str]
) -> dict[str, list[PostMediaResponse]]:
    media: dict[str, list[PostMediaResponse]] = {}
    if not post_ids:
        return media
    placeholders = ",".join("?" for _ in post_ids)
    rows = db.execute(
        f"SELECT post_id, artifact_id, alt_text FROM post_media WHERE post_id IN ({placeholders}) "
        "ORDER BY post_id, position ASC",
        tuple(post_ids),
    )
    for row in rows:
        artifact_id = row["artifact_id"]
        media.setdefault(row["post_id"], []).append(
            PostMediaResponse(
                artifact_id=artifact_id,
                alt=row["alt_text"],
                raw_url=artifact_raw_url(artifact_id),
            )
        )
    return media


def _post_response(
    row: sqlite3.Row,
    links_by_post: dict[str, list[str]],
    media_by_post: dict[str, list[PostMediaResponse]],
) -> PostResponse:
    profile = ProfileSummary(
        handle=row["profile_handle"],
        display_name=row["profile_display_name"],
        avatar_artifact_id=row["profile_avatar_artifact_id"],
        avatar_url=_avatar_url(row["profile_avatar_artifact_id"]),
    )
    reply_to: ReplySummaryResponse | None = None
    if row["parent_id"] is not None:
        reply_to = ReplySummaryResponse(
            id=row["parent_id"],
            profile=ProfileSummary(
                handle=row["parent_profile_handle"],
                display_name=row["parent_profile_display_name"],
                avatar_artifact_id=row["parent_profile_avatar_artifact_id"],
                avatar_url=_avatar_url(row["parent_profile_avatar_artifact_id"]),
            ),
            body=row["parent_body"],
            created_at=row["parent_created_at"],
        )
    post_id = row["id"]
    return PostResponse(
        id=post_id,
        profile=profile,
        body=row["body"],
        links=links_by_post.get(post_id, []),
        media=media_by_post.get(post_id, []),
        reply_to=reply_to,
        created_at=row["created_at"],
    )


def list_profiles() -> ProfileListResponse:
    with _transaction() as db:
        rows = db.execute(
            "SELECT handle, display_name, bio, avatar_artifact_id, version, "
            "created_at, updated_at FROM profiles ORDER BY handle ASC LIMIT ?",
            (MAX_PROFILES,),
        ).fetchall()
    return ProfileListResponse(profiles=[_profile_response(row) for row in rows])


def get_profile(handle: str) -> ProfileResponse:
    handle = validate_handle(handle)
    with _transaction() as db:
        row = db.execute(
            "SELECT handle, display_name, bio, avatar_artifact_id, version, "
            "created_at, updated_at FROM profiles WHERE handle = ?",
            (handle,),
        ).fetchone()
    if row is None:
        raise TimelineError(404, "profile_not_found", "profile was not found.")
    return _profile_response(row)


def list_posts(
    *,
    before: str | None = None,
    limit: int = DEFAULT_POST_LIMIT,
    profile: str | None = None,
) -> PostPageResponse:
    if type(limit) is not int or not 1 <= limit <= MAX_POST_LIMIT:
        raise TimelineError(
            422,
            "invalid_request",
            f"limit must be an integer from 1 to {MAX_POST_LIMIT}.",
        )
    before_seq = decode_post_cursor(before) if before is not None else None
    profile_handle = validate_handle(profile) if profile is not None else None

    with _transaction() as db:
        where: list[str] = []
        params: list[object] = []
        if profile_handle is not None:
            exists = db.execute(
                "SELECT 1 FROM profiles WHERE handle = ?", (profile_handle,)
            ).fetchone()
            if exists is None:
                raise TimelineError(404, "profile_not_found", "profile was not found.")
            where.append("p.profile_handle = ?")
            params.append(profile_handle)
        if before_seq is not None:
            where.append("p.seq < ?")
            params.append(before_seq)
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        rows = db.execute(
            f"{_POST_SELECT} {where_sql} ORDER BY p.seq DESC LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
        page_rows = rows[:limit]
        has_more = len(rows) > limit
        post_ids = [row["id"] for row in page_rows]
        links_by_post = _links_for(db, post_ids)
        media_by_post = _media_for(db, post_ids)
        posts = [_post_response(row, links_by_post, media_by_post) for row in page_rows]
        next_cursor = encode_post_cursor(page_rows[-1]["seq"]) if has_more else None
        return PostPageResponse(posts=posts, next_cursor=next_cursor)


def get_post(post_id: str) -> PostDetailResponse:
    post_id = validate_post_id(post_id)
    with _transaction() as db:
        post_row = db.execute(
            f"{_POST_SELECT} WHERE p.id = ?",
            (post_id,),
        ).fetchone()
        if post_row is None:
            raise TimelineError(404, "post_not_found", "post was not found.")
        parent_row: sqlite3.Row | None = None
        if post_row["reply_to_id"] is not None:
            parent_row = db.execute(
                f"{_POST_SELECT} WHERE p.id = ?",
                (post_row["reply_to_id"],),
            ).fetchone()
        reply_rows = db.execute(
            f"{_POST_SELECT} WHERE p.reply_to_id = ? ORDER BY p.seq ASC LIMIT ?",
            (post_id, MAX_REPLIES),
        ).fetchall()
        reply_count = int(
            db.execute(
                "SELECT count(1) FROM posts WHERE reply_to_id = ?",
                (post_id,),
            ).fetchone()[0]
        )
        all_rows = [
            post_row,
            *([] if parent_row is None else [parent_row]),
            *reply_rows,
        ]
        all_ids = list(dict.fromkeys(row["id"] for row in all_rows))
        links_by_post = _links_for(db, all_ids)
        media_by_post = _media_for(db, all_ids)
        post = _post_response(post_row, links_by_post, media_by_post)
        parent = (
            _post_response(parent_row, links_by_post, media_by_post)
            if parent_row is not None
            else None
        )
        replies = [
            _post_response(row, links_by_post, media_by_post) for row in reply_rows
        ]
        return PostDetailResponse(
            post=post,
            parent=parent,
            replies=replies,
            reply_count=reply_count,
        )


def upsert_profile(
    handle: str,
    payload: ProfileUpsertRequest,
    author: Author,
) -> tuple[ProfileResponse, bool]:
    """Create an absent profile or compare-and-set update an existing profile."""
    handle = validate_handle(handle)
    with _transaction(write=True) as db:
        row = db.execute(
            "SELECT handle, display_name, bio, avatar_artifact_id, version, "
            "created_at, updated_at FROM profiles WHERE handle = ?",
            (handle,),
        ).fetchone()
        if row is None:
            if payload.expected_version is not None:
                raise TimelineError(
                    409,
                    "stale_update",
                    "profile does not exist; omit expected_version to create it.",
                )
            count = int(db.execute("SELECT count(1) FROM profiles").fetchone()[0])
            if count >= MAX_PROFILES:
                raise TimelineError(
                    409,
                    "profile_limit_reached",
                    f"maximum number of profiles ({MAX_PROFILES}) has been reached.",
                )
            now = _now()
            db.execute(
                """INSERT INTO profiles (
                     handle, display_name, bio, avatar_artifact_id, version,
                     created_at, updated_at, created_by, created_login,
                     updated_by, updated_login
                   ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
                (
                    handle,
                    payload.display_name,
                    payload.bio,
                    payload.avatar_artifact_id,
                    now,
                    now,
                    author.name,
                    author.login,
                    author.name,
                    author.login,
                ),
            )
            created_row = db.execute(
                "SELECT handle, display_name, bio, avatar_artifact_id, version, "
                "created_at, updated_at FROM profiles WHERE handle = ?",
                (handle,),
            ).fetchone()
            return _profile_response(created_row), True

        current = _profile_response(row)
        if payload.expected_version is None:
            raise TimelineError(
                409,
                "stale_update",
                "profile already exists; pass expected_version to update it.",
                current=current.model_dump(),
            )
        if payload.expected_version != row["version"]:
            raise TimelineError(
                409,
                "stale_update",
                "profile version does not match current version.",
                current=current.model_dump(),
            )
        now = _now(previous=row["updated_at"])
        next_version = row["version"] + 1
        db.execute(
            """UPDATE profiles
               SET display_name = ?,
                   bio = ?,
                   avatar_artifact_id = ?,
                   version = ?,
                   updated_at = ?,
                   updated_by = ?,
                   updated_login = ?
               WHERE handle = ? AND version = ?""",
            (
                payload.display_name,
                payload.bio,
                payload.avatar_artifact_id,
                next_version,
                now,
                author.name,
                author.login,
                handle,
                row["version"],
            ),
        )
        updated_row = db.execute(
            "SELECT handle, display_name, bio, avatar_artifact_id, version, "
            "created_at, updated_at FROM profiles WHERE handle = ?",
            (handle,),
        ).fetchone()
        return _profile_response(updated_row), False


_DISALLOWED_TITLE_UNICODE = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))


def _encode_activity_metadata(metadata: dict[str, str]) -> str:
    raw = json.dumps(
        metadata,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    if len(raw) > MAX_ACTIVITY_METADATA_BYTES:
        raise ValueError("activity event metadata exceeds UTF-8 byte limit")
    return raw.decode("utf-8")


def _prepare_post_created_event(
    *,
    post_id: str,
    profile_handle: str,
    occurred_at: str,
    author: Author,
) -> dict[str, object]:
    validated_post_id = validate_post_id(post_id)
    validated_handle = validate_handle(profile_handle)
    author_name, author_login = validate_activity_author(author)
    stamp = validate_occurred_at(occurred_at)
    event_title = f"@{validated_handle} posted an update"
    if (
        not 1 <= len(event_title) <= MAX_ACTIVITY_EVENT_TITLE_CHARS
        or any(
            unicodedata.category(ch) in _DISALLOWED_TITLE_UNICODE for ch in event_title
        )
        or len(event_title.encode("utf-8")) > MAX_ACTIVITY_EVENT_TITLE_BYTES
    ):
        raise ValueError("activity event title violates wire bounds")
    metadata = {
        "profile_handle": validated_handle,
        "post_id": validated_post_id,
    }
    return {
        "kind": ACTIVITY_EVENT_KIND_POST_CREATED,
        "object_id": validated_post_id,
        "event_title": event_title,
        "author_name": author_name,
        "author_login": author_login,
        "occurred_at": stamp,
        "metadata_json": _encode_activity_metadata(metadata),
    }


def _append_post_created_event(
    db: sqlite3.Connection,
    *,
    post_id: str,
    profile_handle: str,
    occurred_at: str,
    author: Author,
) -> int:
    """Validate and insert one canonical post_created receipt in the caller's transaction."""
    values = _prepare_post_created_event(
        post_id=post_id,
        profile_handle=profile_handle,
        occurred_at=occurred_at,
        author=author,
    )
    cursor = db.execute(
        """INSERT INTO activity_events (
             kind, object_id, event_title, author_name, author_login,
             occurred_at, metadata_json
           ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            values["kind"],
            values["object_id"],
            values["event_title"],
            values["author_name"],
            values["author_login"],
            values["occurred_at"],
            values["metadata_json"],
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _activity_event_response(row: sqlite3.Row) -> ActivityEventResponse:
    raw_metadata = row["metadata_json"]
    if (
        not isinstance(raw_metadata, str)
        or len(raw_metadata.encode("utf-8")) > MAX_ACTIVITY_METADATA_BYTES
    ):
        raise ValueError("stored activity event metadata exceeds limit")
    metadata = json.loads(raw_metadata)
    if not isinstance(metadata, dict):
        raise TypeError("stored activity event metadata must be an object")
    author_name, author_login = validate_activity_author(
        Author(row["author_name"], row["author_login"]),
        internal=True,
    )
    occurred_at = validate_occurred_at(row["occurred_at"], internal=True)
    return ActivityEventResponse(
        id=row["id"],
        kind=row["kind"],
        object_id=row["object_id"],
        event_title=row["event_title"],
        author=ActivityEventAuthorResponse(name=author_name, login=author_login),
        occurred_at=occurred_at,
        metadata=PostCreatedMetadataResponse.model_validate(metadata),
    )


def list_activity_events(
    *,
    after: int = 0,
    limit: int = DEFAULT_EVENT_LIMIT,
) -> ActivityEventPageResponse:
    """Return one ascending bounded page of producer-owned activity events."""
    if type(after) is not int or not 0 <= after <= MAX_INTEGER:
        raise TimelineError(
            422,
            "invalid_cursor",
            f"after must be a canonical decimal integer from 0 to {MAX_INTEGER}.",
        )
    if type(limit) is not int or not 1 <= limit <= MAX_EVENT_LIMIT:
        raise TimelineError(
            422,
            "invalid_request",
            f"limit must be a canonical decimal integer from 1 to {MAX_EVENT_LIMIT}.",
        )
    with _transaction() as db:
        rows = db.execute(
            """SELECT id, kind, object_id, event_title, author_name, author_login,
                      occurred_at, metadata_json
               FROM activity_events
               WHERE id > ?
               ORDER BY id ASC
               LIMIT ?""",
            (after, limit + 1),
        ).fetchall()
    page_rows = rows[:limit]
    events = [_activity_event_response(row) for row in page_rows]
    next_after = events[-1].id if events else after
    return ActivityEventPageResponse(
        events=events,
        next_after=next_after,
        has_more=len(rows) > limit,
    )


def create_post(
    payload: PostCreateRequest, author: Author
) -> tuple[PostResponse, bool]:
    """Atomically insert an immutable post, its links, media, and post_created outbox receipt.

    When payload.idempotency_key is provided, it is used as the post ID. Retrying with an
    existing key returns (existing_post, False) iff all normalized persisted fields and the
    resolved authenticated author match, and raises 409 idempotency_conflict otherwise.
    """
    author_name, author_login = validate_activity_author(author)
    validated_author = Author(author_name, author_login)
    with _transaction(write=True) as db:
        if payload.idempotency_key is not None:
            existing = db.execute(
                "SELECT profile_handle, body, reply_to_id, created_by, created_login "
                "FROM posts WHERE id = ?",
                (payload.idempotency_key,),
            ).fetchone()
            if existing is not None:
                links_by_post = _links_for(db, [payload.idempotency_key])
                media_by_post = _media_for(db, [payload.idempotency_key])
                stored_links = links_by_post.get(payload.idempotency_key, [])
                stored_media = [
                    (item.artifact_id, item.alt)
                    for item in media_by_post.get(payload.idempotency_key, [])
                ]
                request_media = [(item.artifact_id, item.alt) for item in payload.media]
                if (
                    existing["profile_handle"] != payload.profile
                    or existing["body"] != payload.body
                    or existing["reply_to_id"] != payload.reply_to
                    or stored_links != payload.links
                    or stored_media != request_media
                    or existing["created_by"] != author_name
                    or existing["created_login"] != author_login
                ):
                    raise TimelineError(
                        409,
                        "idempotency_conflict",
                        "idempotency_key was already used with a different post request.",
                    )
                post_row = db.execute(
                    f"{_POST_SELECT} WHERE p.id = ?",
                    (payload.idempotency_key,),
                ).fetchone()
                return _post_response(post_row, links_by_post, media_by_post), False

        profile_exists = db.execute(
            "SELECT 1 FROM profiles WHERE handle = ?",
            (payload.profile,),
        ).fetchone()
        if profile_exists is None:
            raise TimelineError(404, "profile_not_found", "profile was not found.")
        if payload.reply_to is not None:
            parent_exists = db.execute(
                "SELECT 1 FROM posts WHERE id = ?",
                (payload.reply_to,),
            ).fetchone()
            if parent_exists is None:
                raise TimelineError(
                    404, "post_not_found", "reply_to post was not found."
                )
        post_id = payload.idempotency_key or uuid4().hex
        created_at = _now()
        db.execute(
            """INSERT INTO posts (
                 id, profile_handle, body, reply_to_id,
                 created_at, created_by, created_login
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                post_id,
                payload.profile,
                payload.body,
                payload.reply_to,
                created_at,
                author_name,
                author_login,
            ),
        )
        for position, url in enumerate(payload.links):
            db.execute(
                "INSERT INTO post_links (post_id, position, url) VALUES (?, ?, ?)",
                (post_id, position, url),
            )
        for position, item in enumerate(payload.media):
            db.execute(
                "INSERT INTO post_media (post_id, position, artifact_id, alt_text) "
                "VALUES (?, ?, ?, ?)",
                (post_id, position, item.artifact_id, item.alt),
            )
        _append_post_created_event(
            db,
            post_id=post_id,
            profile_handle=payload.profile,
            occurred_at=created_at,
            author=validated_author,
        )
        post_row = db.execute(
            f"{_POST_SELECT} WHERE p.id = ?",
            (post_id,),
        ).fetchone()
        links_by_post = _links_for(db, [post_id])
        media_by_post = _media_for(db, [post_id])
        return _post_response(post_row, links_by_post, media_by_post), True
