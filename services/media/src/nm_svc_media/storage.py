"""SQLite v1 foundation for media candidates, plans, imports, and delivery outboxes.

All stored paths are normalized root-relative POSIX strings. Candidate and import IDs
are random 32-hex values (`uuid4().hex`), never derived from filesystem identity.
Active-only observation dedupe constraints prevent duplicate active rows for the same
current path/observation tuple while allowing unlimited terminal history and inode reuse.
"""

from __future__ import annotations

import posixpath
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from nm_core.db import BUSY_TIMEOUT, connect, transaction

from .matching import (
    MAX_TITLE_CHARS,
    MIN_MOVIE_YEAR,
    LibraryTargetPlan,
    build_library_target,
    validate_and_normalize_library_title,
)
from .model import (
    ACTIONABLE_CANDIDATE_STATES,
    ACTIVE_CANDIDATE_STATES,
    CANDIDATE_FILE_KINDS,
    CANDIDATE_LOCATIONS,
    CANDIDATE_STATES,
    CAPTURE_PHASES,
    DEFAULT_CANDIDATE_LIST_LIMIT,
    OUTBOX_KINDS,
    PLAN_PHASES,
    REVIEW_REASONS,
    CandidateDetailRecord,
    CandidateFileInput,
    CandidateFileRecord,
    CandidateListPage,
    CandidateRecord,
    ConflictError,
    DeliveryOutboxRecord,
    ImportPlanRecord,
    ImportRecord,
    NotFoundError,
    PendingOutboxItem,
    SchemaError,
    StorageStatusSummary,
    ValidationError,
    import_staging_relpath,
    review_target_relpath,
    validate_basename,
    validate_hex32_id,
    validate_list_bounds,
    validate_outbox_error_code,
    validate_relpath,
    validate_sha256,
)

V1_TABLES: frozenset[str] = frozenset(
    {
        "candidates",
        "candidate_files",
        "import_plans",
        "imports",
        "delivery_outbox",
        "web_uploads",
        "media_links",
        "media_removals",
        "media_removal_members",
        "library_dirty",
    }
)

_ACTIVE_STATES_SQL = (
    "('observing', 'matching', 'review', 'queued', "
    "'staging', 'publishing', 'blocked_space')"
)

V1_STATEMENTS: tuple[str, ...] = (
    """
CREATE TABLE IF NOT EXISTS candidates (
  id TEXT PRIMARY KEY
    CHECK (length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
  state TEXT NOT NULL
    CHECK (state IN (
      'observing', 'matching', 'review', 'queued',
      'staging', 'publishing', 'imported',
      'blocked_space', 'conflict', 'failed'
    )),
  location TEXT NOT NULL
    CHECK (location IN ('incoming', 'staging', 'review', 'movies')),
  source_relpath TEXT NOT NULL
    CHECK (length(source_relpath) > 0 AND substr(source_relpath, 1, 1) != '/'),
  parsed_title TEXT,
  parsed_year INTEGER
    CHECK (parsed_year IS NULL OR parsed_year BETWEEN 1888 AND 9999),
  proposed_title TEXT,
  proposed_year INTEGER
    CHECK (proposed_year IS NULL OR proposed_year BETWEEN 1888 AND 9999),
  review_reason TEXT
    CHECK (review_reason IS NULL OR review_reason IN (
      'title_missing', 'year_missing', 'no_match', 'ambiguous_match',
      'metadata_unavailable', 'name_collision', 'space_reserve',
      'source_changed', 'move_failed'
    )),
  version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
  first_seen_at TEXT NOT NULL,
  stable_since TEXT,
  updated_at TEXT NOT NULL
)
""",
    """
CREATE INDEX IF NOT EXISTS candidates_state_updated_idx
  ON candidates(state, updated_at DESC)
""",
    """
CREATE TABLE IF NOT EXISTS candidate_files (
  candidate_id TEXT NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('video', 'subtitle')),
  current_relpath TEXT NOT NULL
    CHECK (length(current_relpath) > 0 AND substr(current_relpath, 1, 1) != '/'),
  source_dev INTEGER NOT NULL CHECK (source_dev >= 0),
  source_ino INTEGER NOT NULL CHECK (source_ino >= 0),
  size INTEGER NOT NULL CHECK (size >= 0),
  mtime_ns INTEGER NOT NULL CHECK (mtime_ns >= 0),
  sha256 TEXT
    CHECK (sha256 IS NULL OR (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*')),
  capture_phase TEXT NOT NULL DEFAULT 'source'
    CHECK (capture_phase IN ('source', 'captured')),
  is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
  source_relpath TEXT
    CHECK (source_relpath IS NULL OR (length(source_relpath) > 0 AND substr(source_relpath, 1, 1) != '/')),
  dest_basename TEXT
    CHECK (dest_basename IS NULL OR (length(dest_basename) > 0 AND instr(dest_basename, '/') = 0)),
  PRIMARY KEY (candidate_id, current_relpath)
)
""",
    """
CREATE UNIQUE INDEX IF NOT EXISTS candidate_files_active_relpath_uq
  ON candidate_files(current_relpath)
  WHERE is_active = 1
""",
    """
CREATE UNIQUE INDEX IF NOT EXISTS candidate_files_active_observation_uq
  ON candidate_files(
    current_relpath,
    source_dev,
    source_ino,
    size,
    mtime_ns,
    COALESCE(sha256, '')
  )
  WHERE is_active = 1
""",
    """
CREATE INDEX IF NOT EXISTS candidate_files_active_lookup_idx
  ON candidate_files(source_dev, source_ino, size, mtime_ns)
  WHERE is_active = 1
""",
    f"""
CREATE TRIGGER IF NOT EXISTS candidate_files_insert_active_guard
BEFORE INSERT ON candidate_files
BEGIN
  SELECT CASE
    WHEN (
      SELECT CASE WHEN state IN {_ACTIVE_STATES_SQL} THEN 1 ELSE 0 END
      FROM candidates
      WHERE id = NEW.candidate_id
    ) != NEW.is_active
    THEN RAISE(ABORT, 'candidate_files.is_active must match candidate active state')
  END;
END
""",
    f"""
CREATE TRIGGER IF NOT EXISTS candidate_files_update_active_guard
BEFORE UPDATE OF is_active ON candidate_files
BEGIN
  SELECT CASE
    WHEN (
      SELECT CASE WHEN state IN {_ACTIVE_STATES_SQL} THEN 1 ELSE 0 END
      FROM candidates
      WHERE id = NEW.candidate_id
    ) != NEW.is_active
    THEN RAISE(ABORT, 'candidate_files.is_active must match candidate active state')
  END;
END
""",
    f"""
CREATE TRIGGER IF NOT EXISTS candidates_sync_files_active
AFTER UPDATE OF state ON candidates
BEGIN
  UPDATE candidate_files
  SET is_active = CASE WHEN NEW.state IN {_ACTIVE_STATES_SQL} THEN 1 ELSE 0 END
  WHERE candidate_id = NEW.id;
END
""",
    """
CREATE TABLE IF NOT EXISTS import_plans (
  candidate_id TEXT PRIMARY KEY REFERENCES candidates(id) ON DELETE CASCADE,
  staging_relpath TEXT NOT NULL UNIQUE
    CHECK (length(staging_relpath) > 0 AND substr(staging_relpath, 1, 1) != '/'),
  target_relpath TEXT NOT NULL UNIQUE
    CHECK (length(target_relpath) > 0 AND substr(target_relpath, 1, 1) != '/'),
  normalized_title TEXT NOT NULL
    CHECK (length(normalized_title) BETWEEN 1 AND 255),
  year INTEGER NOT NULL CHECK (year BETWEEN 1888 AND 9999),
  provider_kind TEXT,
  provider_id TEXT,
  phase TEXT NOT NULL
    CHECK (phase IN ('planned', 'capturing', 'captured', 'prepared', 'published')),
  created_at TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS imports (
  id TEXT PRIMARY KEY
    CHECK (length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
  candidate_id TEXT NOT NULL UNIQUE REFERENCES candidates(id),
  target_relpath TEXT NOT NULL UNIQUE
    CHECK (length(target_relpath) > 0 AND substr(target_relpath, 1, 1) != '/'),
  title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 255),
  year INTEGER NOT NULL CHECK (year BETWEEN 1888 AND 9999),
  imported_at TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS delivery_outbox (
  import_id TEXT NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('jellyfin_refresh', 'timeline_post')),
  state TEXT NOT NULL DEFAULT 'pending'
    CHECK (state IN ('pending', 'delivered')),
  attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  next_attempt_at TEXT NOT NULL,
  last_error_code TEXT,
  delivered_at TEXT,
  PRIMARY KEY (import_id, kind)
)
""",
    """
CREATE INDEX IF NOT EXISTS delivery_outbox_pending_idx
  ON delivery_outbox(state, next_attempt_at)
""",
    # NM-309: browser upload journal, one row per tab upload (client UUID). A
    # `canceled` row only fences its UUID. `volume_dev`/`file_ino` are the partial's
    # identity, which the rename at completion keeps: the final file's identity.
    # `final_leaf` is the recorded rename target from `publishing` on (the sent
    # `name`, or its next collision name when that is taken).
    """
CREATE TABLE IF NOT EXISTS web_uploads (
  id TEXT PRIMARY KEY
    CHECK (length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
  client_id TEXT NOT NULL UNIQUE CHECK (length(client_id) = 36),
  phase TEXT NOT NULL
    CHECK (phase IN ('receiving', 'publishing', 'complete', 'canceled', 'outcome_unknown')),
  name TEXT CHECK (name IS NULL OR (length(name) > 0 AND instr(name, '/') = 0)),
  size INTEGER CHECK (size IS NULL OR size > 0),
  committed INTEGER CHECK (committed IS NULL OR committed >= 0),
  volume_dev INTEGER CHECK (volume_dev IS NULL OR volume_dev >= 0),
  file_ino INTEGER CHECK (file_ino IS NULL OR file_ino >= 0),
  mtime_ns INTEGER CHECK (mtime_ns IS NULL OR mtime_ns >= 0),
  final_leaf TEXT CHECK (final_leaf IS NULL OR (length(final_leaf) > 0 AND instr(final_leaf, '/') = 0)),
  candidate_id TEXT,
  updated_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  CHECK (phase != 'receiving' OR (name IS NOT NULL AND size IS NOT NULL
    AND committed IS NOT NULL AND committed <= size AND file_ino IS NOT NULL)),
  CHECK (phase != 'publishing' OR (name IS NOT NULL AND size IS NOT NULL
    AND file_ino IS NOT NULL AND mtime_ns IS NOT NULL AND final_leaf IS NOT NULL)),
  CHECK (phase != 'complete' OR (final_leaf IS NOT NULL AND file_ino IS NOT NULL
    AND size IS NOT NULL AND mtime_ns IS NOT NULL))
)
""",
    """
CREATE INDEX IF NOT EXISTS web_uploads_expiry_idx ON web_uploads(expires_at)
""",
    # NM-309: import-scoped Jellyfin native item link cache (no secrets, no URLs).
    """
CREATE TABLE IF NOT EXISTS media_links (
  import_id TEXT PRIMARY KEY REFERENCES imports(id) ON DELETE CASCADE,
  media_root TEXT NOT NULL CHECK (substr(media_root, 1, 1) = '/'),
  video_relpath TEXT NOT NULL
    CHECK (length(video_relpath) > 0 AND substr(video_relpath, 1, 1) != '/'),
  item_id TEXT CHECK (item_id IS NULL OR (length(item_id) = 32 AND item_id NOT GLOB '*[^0-9a-f]*')),
  attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  checked_at TEXT,
  next_check_at TEXT NOT NULL
)
""",
    """
CREATE INDEX IF NOT EXISTS candidates_first_seen_idx ON candidates(first_seen_at DESC, id DESC)
""",
    # NM-309: confirmed removal intents. A row is the hold on its candidate and member
    # identities from claim until the final commit (or offline resolution). No foreign
    # key: the final transaction deletes the candidate and this row together.
    """
CREATE TABLE IF NOT EXISTS media_removals (
  candidate_id TEXT PRIMARY KEY
    CHECK (length(candidate_id) = 32 AND candidate_id NOT GLOB '*[^0-9a-f]*'),
  slot TEXT NOT NULL UNIQUE
    CHECK (length(slot) = 32 AND slot NOT GLOB '*[^0-9a-f]*'),
  phase TEXT NOT NULL CHECK (phase IN ('claimed', 'captured')),
  conflict INTEGER NOT NULL DEFAULT 0 CHECK (conflict IN (0, 1)),
  confirmed_version INTEGER NOT NULL
    CHECK (typeof(confirmed_version) = 'integer' AND confirmed_version > 0),
  published INTEGER NOT NULL CHECK (published IN (0, 1)),
  volume_dev INTEGER NOT NULL
    CHECK (typeof(volume_dev) = 'integer' AND volume_dev >= 0),
  private_ino INTEGER NOT NULL
    CHECK (typeof(private_ino) = 'integer' AND private_ino >= 0),
  parent_ino INTEGER NOT NULL
    CHECK (typeof(parent_ino) = 'integer' AND parent_ino >= 0),
  source_leaf TEXT NOT NULL
    CHECK (typeof(source_leaf) = 'text' AND length(source_leaf) > 0
      AND instr(source_leaf, '/') = 0),
  dir_ino INTEGER NOT NULL CHECK (typeof(dir_ino) = 'integer' AND dir_ino >= 0),
  member_count INTEGER NOT NULL
    CHECK (typeof(member_count) = 'integer' AND member_count > 0),
  roster_sha256 TEXT NOT NULL
    CHECK (typeof(roster_sha256) = 'text' AND length(roster_sha256) = 64
      AND roster_sha256 NOT GLOB '*[^0-9a-f]*'),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)
""",
    # NM-309: the exact members of a removal, one typed row each (never free text).
    # The intent froze their count and roster digest; every reader recomputes both.
    """
CREATE TABLE IF NOT EXISTS media_removal_members (
  candidate_id TEXT NOT NULL
    REFERENCES media_removals(candidate_id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (typeof(ordinal) = 'integer' AND ordinal >= 0),
  name TEXT NOT NULL
    CHECK (typeof(name) = 'text' AND length(name) > 0 AND instr(name, '/') = 0),
  dev INTEGER NOT NULL CHECK (typeof(dev) = 'integer' AND dev >= 0),
  ino INTEGER NOT NULL CHECK (typeof(ino) = 'integer' AND ino >= 0),
  size INTEGER NOT NULL CHECK (typeof(size) = 'integer' AND size >= 0),
  mtime_ns INTEGER NOT NULL CHECK (typeof(mtime_ns) = 'integer' AND mtime_ns >= 0),
  sha256 TEXT NOT NULL
    CHECK (typeof(sha256) = 'text' AND length(sha256) = 64
      AND sha256 NOT GLOB '*[^0-9a-f]*'),
  PRIMARY KEY (candidate_id, ordinal),
  UNIQUE (candidate_id, name)
)
""",
    # NM-309: one durable "library changed" generation for the post-delete refresh.
    """
CREATE TABLE IF NOT EXISTS library_dirty (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  generation INTEGER NOT NULL CHECK (generation > 0),
  pending INTEGER NOT NULL CHECK (pending IN (0, 1)),
  due_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  last_error TEXT
)
""",
)


def new_id() -> str:
    """Generate a random durable 32-hex identifier (never derived from filesystem identity)."""
    return uuid4().hex


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


_SYNCHRONOUS_FULL = 2


def _require_synchronous_full(db: sqlite3.Connection) -> None:
    """Upload journal commits must survive a process kill: never run below FULL."""
    db.execute("PRAGMA synchronous = FULL")
    if db.execute("PRAGMA synchronous").fetchone()[0] != _SYNCHRONOUS_FULL:
        raise sqlite3.OperationalError("could not enable synchronous=FULL")


def _open_db(database: Path | None = None) -> sqlite3.Connection:
    if database is None:
        db = connect("media")
        try:
            _require_synchronous_full(db)
        except BaseException:
            db.close()
            raise
        return db
    database.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(database, timeout=BUSY_TIMEOUT)
    try:
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("could not enable WAL mode")
        db.execute("PRAGMA foreign_keys = ON")
        if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise sqlite3.OperationalError("could not enable foreign keys")
        _require_synchronous_full(db)
        db.row_factory = sqlite3.Row
    except BaseException:
        db.close()
        raise
    return db


@contextmanager
def _tx(
    database: Path | None = None, *, write: bool = False
) -> Iterator[sqlite3.Connection]:
    with closing(_open_db(database)) as db, transaction(db, write=write):
        yield db


def initialize(database: Path | None = None) -> None:
    """Create the additive media v1 SQLite tables, indexes, and active-dedupe triggers."""
    try:
        with closing(_open_db(database)) as db:
            with transaction(db, write=True):
                for statement in V1_STATEMENTS:
                    db.execute(statement)
            tables = {
                row["name"]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            missing = V1_TABLES - tables
            if missing:
                raise SchemaError("media schema missing expected tables.")
    except SchemaError:
        raise
    except sqlite3.Error as exc:
        raise SchemaError("media schema initialization failed.") from exc


def _row_to_file(row: sqlite3.Row) -> CandidateFileRecord:
    return CandidateFileRecord(
        candidate_id=row["candidate_id"],
        kind=row["kind"],
        current_relpath=row["current_relpath"],
        source_dev=row["source_dev"],
        source_ino=row["source_ino"],
        size=row["size"],
        mtime_ns=row["mtime_ns"],
        sha256=row["sha256"],
        capture_phase=row["capture_phase"],
        is_active=bool(row["is_active"]),
        source_relpath=row["source_relpath"],
        dest_basename=row["dest_basename"],
    )


def _load_candidate_with_files(
    db: sqlite3.Connection, candidate_id: str
) -> CandidateRecord | None:
    row = db.execute(
        "SELECT * FROM candidates WHERE id = ?",
        (candidate_id,),
    ).fetchone()
    if row is None:
        return None
    file_rows = db.execute(
        "SELECT * FROM candidate_files WHERE candidate_id = ? ORDER BY current_relpath ASC",
        (candidate_id,),
    ).fetchall()
    return CandidateRecord(
        id=row["id"],
        state=row["state"],
        location=row["location"],
        source_relpath=row["source_relpath"],
        parsed_title=row["parsed_title"],
        parsed_year=row["parsed_year"],
        proposed_title=row["proposed_title"],
        proposed_year=row["proposed_year"],
        review_reason=row["review_reason"],
        version=row["version"],
        first_seen_at=row["first_seen_at"],
        stable_since=row["stable_since"],
        updated_at=row["updated_at"],
        files=tuple(_row_to_file(f) for f in file_rows),
    )


def _validate_candidate_file_input(item: CandidateFileInput) -> CandidateFileInput:
    if item.kind not in CANDIDATE_FILE_KINDS:
        raise ValidationError("invalid_file_kind", "Invalid candidate file kind.")
    if item.capture_phase not in CAPTURE_PHASES:
        raise ValidationError("invalid_capture_phase", "Invalid capture phase.")
    relpath = validate_relpath(item.current_relpath)
    source_relpath = (
        validate_relpath(item.source_relpath)
        if item.source_relpath is not None
        else None
    )
    dest_basename = validate_basename(item.dest_basename)
    sha256 = validate_sha256(item.sha256)
    for field_val, code in (
        (item.source_dev, "invalid_dev"),
        (item.source_ino, "invalid_ino"),
        (item.size, "invalid_size"),
        (item.mtime_ns, "invalid_mtime"),
    ):
        if type(field_val) is not int or field_val < 0:
            raise ValidationError(
                code, "Filesystem stat value must be a non-negative integer."
            )
    return CandidateFileInput(
        kind=item.kind,
        current_relpath=relpath,
        source_dev=item.source_dev,
        source_ino=item.source_ino,
        size=item.size,
        mtime_ns=item.mtime_ns,
        sha256=sha256,
        capture_phase=item.capture_phase,
        source_relpath=source_relpath,
        dest_basename=dest_basename,
    )


def create_observed_candidate(
    *,
    source_relpath: str,
    files: Sequence[CandidateFileInput],
    state: str = "observing",
    location: str = "incoming",
    parsed_title: str | None = None,
    parsed_year: int | None = None,
    proposed_title: str | None = None,
    proposed_year: int | None = None,
    review_reason: str | None = None,
    stable_since: str | None = None,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Insert a new candidate with a fresh random 32-hex ID and observed files."""
    if state not in CANDIDATE_STATES:
        raise ValidationError("invalid_state", "Invalid candidate state.")
    if location not in CANDIDATE_LOCATIONS:
        raise ValidationError("invalid_location", "Invalid candidate location.")
    if review_reason is not None and review_reason not in REVIEW_REASONS:
        raise ValidationError("invalid_review_reason", "Invalid review reason.")
    if not files:
        raise ValidationError("empty_files", "At least one observed file is required.")

    clean_source = validate_relpath(source_relpath)
    clean_files = [_validate_candidate_file_input(item) for item in files]
    candidate_id = new_id()
    ts = utc_now() if now is None else now
    is_active = 1 if state in ACTIVE_CANDIDATE_STATES else 0

    try:
        with _tx(database, write=True) as db:
            db.execute(
                """
                INSERT INTO candidates (
                  id, state, location, source_relpath,
                  parsed_title, parsed_year, proposed_title, proposed_year,
                  review_reason, version, first_seen_at, stable_since, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    candidate_id,
                    state,
                    location,
                    clean_source,
                    parsed_title,
                    parsed_year,
                    proposed_title,
                    proposed_year,
                    review_reason,
                    ts,
                    stable_since,
                    ts,
                ),
            )
            for item in clean_files:
                db.execute(
                    """
                    INSERT INTO candidate_files (
                      candidate_id, kind, current_relpath,
                      source_dev, source_ino, size, mtime_ns,
                      sha256, capture_phase, is_active,
                      source_relpath, dest_basename
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        candidate_id,
                        item.kind,
                        item.current_relpath,
                        item.source_dev,
                        item.source_ino,
                        item.size,
                        item.mtime_ns,
                        item.sha256,
                        item.capture_phase,
                        is_active,
                        item.source_relpath,
                        item.dest_basename,
                    ),
                )
            record = _load_candidate_with_files(db, candidate_id)
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "active_observation_conflict",
            "An active candidate already owns this observed path or file.",
        ) from exc

    assert record is not None
    return record


def get_candidate(
    candidate_id: str, *, database: Path | None = None
) -> CandidateRecord:
    """Fetch a candidate and its files by random 32-hex ID."""
    clean_id = validate_hex32_id(candidate_id)
    with _tx(database, write=False) as db:
        record = _load_candidate_with_files(db, clean_id)
    if record is None:
        raise NotFoundError("candidate_not_found", "Candidate not found.")
    return record


def find_active_observation(
    *,
    current_relpath: str,
    source_dev: int,
    source_ino: int,
    size: int,
    mtime_ns: int,
    sha256: str | None = None,
    database: Path | None = None,
) -> CandidateRecord | None:
    """Correlate an active candidate matching current relpath, (dev, ino), and fingerprint."""
    clean_path = validate_relpath(current_relpath)
    clean_sha = validate_sha256(sha256)
    with _tx(database, write=False) as db:
        row = db.execute(
            """
            SELECT cf.candidate_id
            FROM candidate_files cf
            JOIN candidates c ON c.id = cf.candidate_id
            WHERE cf.is_active = 1
              AND cf.current_relpath = ?
              AND cf.source_dev = ?
              AND cf.source_ino = ?
              AND cf.size = ?
              AND cf.mtime_ns = ?
              AND (
                (? IS NULL AND cf.sha256 IS NULL)
                OR cf.sha256 = ?
              )
            """,
            (
                clean_path,
                source_dev,
                source_ino,
                size,
                mtime_ns,
                clean_sha,
                clean_sha,
            ),
        ).fetchone()
        if row is None:
            return None
        return _load_candidate_with_files(db, row["candidate_id"])


def find_active_by_relpath(
    current_relpath: str, *, database: Path | None = None
) -> CandidateRecord | None:
    """Return the active candidate currently owning `current_relpath`, if any."""
    clean_path = validate_relpath(current_relpath)
    with _tx(database, write=False) as db:
        row = db.execute(
            """
            SELECT candidate_id
            FROM candidate_files
            WHERE is_active = 1 AND current_relpath = ?
            """,
            (clean_path,),
        ).fetchone()
        if row is None:
            return None
        return _load_candidate_with_files(db, row["candidate_id"])


def transition_candidate_state(
    candidate_id: str,
    *,
    expected_version: int,
    new_state: str,
    location: str | None = None,
    review_reason: str | None = None,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Compare-and-set candidate state transition; syncs active dedupe flag via trigger."""
    clean_id = validate_hex32_id(candidate_id)
    if new_state not in CANDIDATE_STATES:
        raise ValidationError("invalid_state", "Invalid candidate state.")
    if location is not None and location not in CANDIDATE_LOCATIONS:
        raise ValidationError("invalid_location", "Invalid candidate location.")
    if review_reason is not None and review_reason not in REVIEW_REASONS:
        raise ValidationError("invalid_review_reason", "Invalid review reason.")
    ts = utc_now() if now is None else now

    try:
        with _tx(database, write=True) as db:
            current = db.execute(
                "SELECT version, location, review_reason FROM candidates WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if current is None:
                raise NotFoundError("candidate_not_found", "Candidate not found.")
            if current["version"] != expected_version:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            next_location = current["location"] if location is None else location
            next_reason = (
                current["review_reason"] if review_reason is None else review_reason
            )
            cursor = db.execute(
                """
                UPDATE candidates
                SET state = ?,
                    location = ?,
                    review_reason = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    new_state,
                    next_location,
                    next_reason,
                    ts,
                    clean_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            record = _load_candidate_with_files(db, clean_id)
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "active_observation_conflict",
            "Cannot reactivate a candidate whose current path is owned by another active row.",
        ) from exc

    assert record is not None
    return record


def _row_to_import_plan(row: sqlite3.Row) -> ImportPlanRecord:
    return ImportPlanRecord(
        candidate_id=row["candidate_id"],
        staging_relpath=row["staging_relpath"],
        target_relpath=row["target_relpath"],
        normalized_title=row["normalized_title"],
        year=row["year"],
        provider_kind=row["provider_kind"],
        provider_id=row["provider_id"],
        phase=row["phase"],
        created_at=row["created_at"],
    )


def _target_dir_claimed_in_tx(db: sqlite3.Connection, target_dir: str) -> bool:
    clean_dir = validate_relpath(target_dir)
    prefix = f"{clean_dir.casefold()}/"
    lower_dir = clean_dir.casefold()
    for table in ("import_plans", "imports"):
        rows = db.execute(f"SELECT target_relpath FROM {table}").fetchall()
        for row in rows:
            existing = str(row["target_relpath"]).casefold()
            if existing == lower_dir or existing.startswith(prefix):
                return True
    return False


def _replace_candidate_files_in_tx(
    db: sqlite3.Connection,
    candidate_id: str,
    files: Sequence[CandidateFileInput],
    *,
    is_active: int,
) -> None:
    db.execute("DELETE FROM candidate_files WHERE candidate_id = ?", (candidate_id,))
    for item in files:
        db.execute(
            """
            INSERT INTO candidate_files (
              candidate_id, kind, current_relpath,
              source_dev, source_ino, size, mtime_ns,
              sha256, capture_phase, is_active,
              source_relpath, dest_basename
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                candidate_id,
                item.kind,
                item.current_relpath,
                item.source_dev,
                item.source_ino,
                item.size,
                item.mtime_ns,
                item.sha256,
                item.capture_phase,
                is_active,
                item.source_relpath,
                item.dest_basename,
            ),
        )


def _validate_planned_files(
    files: Sequence[CandidateFileInput],
) -> list[CandidateFileInput]:
    if not files:
        raise ValidationError("empty_files", "At least one planned file is required.")
    cleaned = [_validate_candidate_file_input(item) for item in files]
    seen_dest: set[str] = set()
    for item in cleaned:
        if (
            item.sha256 is None
            or item.source_relpath is None
            or item.dest_basename is None
            or item.capture_phase != "source"
        ):
            raise ValidationError(
                "incomplete_plan_member",
                "Every planned member requires sha256, source_relpath, dest_basename, and source phase.",
            )
        dest_key = item.dest_basename.casefold()
        if dest_key in seen_dest:
            raise ValidationError(
                "duplicate_dest_basename",
                "Planned members must have unique destination basenames.",
            )
        seen_dest.add(dest_key)
    cleaned.sort(key=lambda item: item.current_relpath)
    return cleaned


def _validate_optional_title(title: str | None, code: str) -> str | None:
    if title is None:
        return None
    if not isinstance(title, str) or not (1 <= len(title) <= 255):
        raise ValidationError(code, "Title must be 1..255 characters.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in title):
        raise ValidationError(code, "Title must not contain control characters.")
    return title


def _validate_optional_year(year: int | None, code: str) -> int | None:
    if year is None:
        return None
    if type(year) is not int or not (1888 <= year <= 9999):
        raise ValidationError(code, "Year must be an integer in 1888..9999.")
    return year


def list_active_candidates(
    *,
    location: str | None = None,
    database: Path | None = None,
) -> tuple[CandidateRecord, ...]:
    """List all active candidates (and their ordered files), optionally filtered by location."""
    if location is not None and location not in CANDIDATE_LOCATIONS:
        raise ValidationError("invalid_location", "Invalid candidate location.")
    with _tx(database, write=False) as db:
        if location is None:
            rows = db.execute(
                f"""
                SELECT id FROM candidates
                WHERE state IN {_ACTIVE_STATES_SQL}
                ORDER BY first_seen_at ASC, source_relpath ASC, id ASC
                """
            ).fetchall()
        else:
            rows = db.execute(
                f"""
                SELECT id FROM candidates
                WHERE state IN {_ACTIVE_STATES_SQL} AND location = ?
                ORDER BY first_seen_at ASC, source_relpath ASC, id ASC
                """,
                (location,),
            ).fetchall()
        records: list[CandidateRecord] = []
        for row in rows:
            loaded = _load_candidate_with_files(db, row["id"])
            if loaded is not None:
                records.append(loaded)
        return tuple(records)


def get_import_plan(
    candidate_id: str, *, database: Path | None = None
) -> ImportPlanRecord | None:
    """Fetch a candidate's durable import plan if one exists."""
    clean_id = validate_hex32_id(candidate_id)
    with _tx(database, write=False) as db:
        row = db.execute(
            "SELECT * FROM import_plans WHERE candidate_id = ?",
            (clean_id,),
        ).fetchone()
        return _row_to_import_plan(row) if row is not None else None


def target_directory_claimed(
    target_dir_relpath: str, *, database: Path | None = None
) -> bool:
    """Return True if any existing import plan or completed import already claims `target_dir_relpath`."""
    with _tx(database, write=False) as db:
        return _target_dir_claimed_in_tx(db, target_dir_relpath)


def update_observing_candidate(
    candidate_id: str,
    *,
    expected_version: int,
    source_relpath: str,
    files: Sequence[CandidateFileInput],
    reset_stable_since: str | None = None,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Update an active observing candidate's observed files and optionally reset stability."""
    clean_id = validate_hex32_id(candidate_id)
    if not files:
        raise ValidationError("empty_files", "At least one observed file is required.")
    clean_source = validate_relpath(source_relpath)
    clean_files = [_validate_candidate_file_input(item) for item in files]
    ts = utc_now() if now is None else now

    try:
        with _tx(database, write=True) as db:
            current = db.execute(
                "SELECT state, version, stable_since FROM candidates WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if current is None:
                raise NotFoundError("candidate_not_found", "Candidate not found.")
            if current["version"] != expected_version:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            if current["state"] not in ("observing", "matching"):
                raise ConflictError(
                    "invalid_state_transition",
                    "Only observing candidates can update observations.",
                )
            next_stable = (
                current["stable_since"]
                if reset_stable_since is None
                else reset_stable_since
            )
            cursor = db.execute(
                """
                UPDATE candidates
                SET state = 'observing',
                    source_relpath = ?,
                    stable_since = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (clean_source, next_stable, ts, clean_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            _replace_candidate_files_in_tx(db, clean_id, clean_files, is_active=1)
            record = _load_candidate_with_files(db, clean_id)
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "active_observation_conflict",
            "An active candidate already owns one of the observed paths.",
        ) from exc

    assert record is not None
    return record


def mark_candidate_conflict(
    candidate_id: str,
    *,
    expected_version: int,
    review_reason: str = "source_changed",
    cancel_unstarted_plan: bool = False,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Transition an uncaptured candidate to terminal `conflict` and release active path locks."""
    clean_id = validate_hex32_id(candidate_id)
    if review_reason not in REVIEW_REASONS:
        raise ValidationError("invalid_review_reason", "Invalid review reason.")
    ts = utc_now() if now is None else now

    with _tx(database, write=True) as db:
        current = db.execute(
            "SELECT version, state FROM candidates WHERE id = ?",
            (clean_id,),
        ).fetchone()
        if current is None:
            raise NotFoundError("candidate_not_found", "Candidate not found.")
        if current["version"] != expected_version:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        captured = db.execute(
            """
            SELECT 1 FROM candidate_files
            WHERE candidate_id = ? AND capture_phase = 'captured'
            LIMIT 1
            """,
            (clean_id,),
        ).fetchone()
        if captured is not None:
            raise ConflictError(
                "captured_candidate_conflict",
                "Cannot mark a captured candidate conflicted from C1.",
            )
        plan = db.execute(
            "SELECT phase FROM import_plans WHERE candidate_id = ?",
            (clean_id,),
        ).fetchone()
        if plan is not None:
            if not cancel_unstarted_plan or plan["phase"] != "planned":
                raise ConflictError(
                    "active_plan_conflict",
                    "Cannot clear an active import plan.",
                )
            db.execute("DELETE FROM import_plans WHERE candidate_id = ?", (clean_id,))
        cursor = db.execute(
            """
            UPDATE candidates
            SET state = 'conflict',
                review_reason = ?,
                version = version + 1,
                updated_at = ?
            WHERE id = ? AND version = ?
            """,
            (review_reason, ts, clean_id, expected_version),
        )
        if cursor.rowcount != 1:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        record = _load_candidate_with_files(db, clean_id)

    assert record is not None
    return record


def commit_review_placement_plan(
    candidate_id: str,
    *,
    expected_version: int,
    review_reason: str,
    parsed_title: str | None,
    parsed_year: int | None,
    proposed_title: str | None,
    proposed_year: int | None,
    files: Sequence[CandidateFileInput],
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Atomically commit a complete immutable C2 review placement plan (`state=staging, location=incoming`)."""
    clean_id = validate_hex32_id(candidate_id)
    if review_reason not in REVIEW_REASONS:
        raise ValidationError("invalid_review_reason", "Invalid review reason.")
    clean_parsed_title = _validate_optional_title(parsed_title, "invalid_parsed_title")
    clean_parsed_year = _validate_optional_year(parsed_year, "invalid_parsed_year")
    clean_proposed_title = _validate_optional_title(
        proposed_title, "invalid_proposed_title"
    )
    clean_proposed_year = _validate_optional_year(
        proposed_year, "invalid_proposed_year"
    )
    clean_files = _validate_planned_files(files)
    ts = utc_now() if now is None else now

    try:
        with _tx(database, write=True) as db:
            current = db.execute(
                "SELECT version, state, location FROM candidates WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if current is None:
                raise NotFoundError("candidate_not_found", "Candidate not found.")
            if current["version"] != expected_version:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            if (
                current["state"] not in ("observing", "matching")
                or current["location"] != "incoming"
            ):
                raise ConflictError(
                    "invalid_state_transition",
                    "Review placement plan requires an observing incoming candidate.",
                )
            existing_plan = db.execute(
                "SELECT 1 FROM import_plans WHERE candidate_id = ?",
                (clean_id,),
            ).fetchone()
            if existing_plan is not None:
                raise ConflictError(
                    "plan_already_exists",
                    "Candidate already has an import plan.",
                )
            cursor = db.execute(
                """
                UPDATE candidates
                SET state = 'staging',
                    location = 'incoming',
                    parsed_title = ?,
                    parsed_year = ?,
                    proposed_title = ?,
                    proposed_year = ?,
                    review_reason = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    clean_parsed_title,
                    clean_parsed_year,
                    clean_proposed_title,
                    clean_proposed_year,
                    review_reason,
                    ts,
                    clean_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            _replace_candidate_files_in_tx(db, clean_id, clean_files, is_active=1)
            record = _load_candidate_with_files(db, clean_id)
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "active_observation_conflict",
            "Failed to commit review placement plan due to active path conflict.",
        ) from exc

    assert record is not None
    return record


def commit_import_plan(
    candidate_id: str,
    *,
    expected_version: int,
    parsed_title: str | None,
    parsed_year: int | None,
    normalized_title: str,
    year: int,
    target_relpath: str,
    provider_kind: str | None,
    provider_id: str | None,
    files: Sequence[CandidateFileInput],
    now: str | None = None,
    database: Path | None = None,
) -> tuple[CandidateRecord, ImportPlanRecord]:
    """Atomically commit a durable C2 auto-import plan (`state=queued, location=incoming`)."""
    clean_id = validate_hex32_id(candidate_id)
    clean_parsed_title = _validate_optional_title(parsed_title, "invalid_parsed_title")
    clean_parsed_year = _validate_optional_year(parsed_year, "invalid_parsed_year")
    clean_norm_title = _validate_optional_title(
        normalized_title, "invalid_normalized_title"
    )
    if clean_norm_title is None:
        raise ValidationError(
            "invalid_normalized_title", "Normalized title is required."
        )
    clean_year = _validate_optional_year(year, "invalid_year")
    if clean_year is None:
        raise ValidationError("invalid_year", "Year is required.")
    clean_target = validate_relpath(target_relpath)
    parts = clean_target.split("/")
    if len(parts) != 3 or parts[0] != "Movies":
        raise ValidationError(
            "invalid_target_relpath",
            "Import target must be Movies/<folder>/<filename>.",
        )
    target_dir = posixpath.dirname(clean_target)
    staging_relpath = import_staging_relpath(clean_id)
    clean_files = _validate_planned_files(files)
    clean_provider_kind = (
        provider_kind[:64] if isinstance(provider_kind, str) and provider_kind else None
    )
    clean_provider_id = (
        provider_id[:128] if isinstance(provider_id, str) and provider_id else None
    )
    ts = utc_now() if now is None else now

    try:
        with _tx(database, write=True) as db:
            current = db.execute(
                "SELECT version, state, location FROM candidates WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if current is None:
                raise NotFoundError("candidate_not_found", "Candidate not found.")
            if current["version"] != expected_version:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            if (
                current["state"] not in ("observing", "matching")
                or current["location"] != "incoming"
            ):
                raise ConflictError(
                    "invalid_state_transition",
                    "Auto-import plan requires an observing incoming candidate.",
                )
            if _target_dir_claimed_in_tx(db, target_dir):
                raise ConflictError(
                    "name_collision",
                    "Target movie directory is already claimed by an existing plan or import.",
                )
            cursor = db.execute(
                """
                UPDATE candidates
                SET state = 'queued',
                    location = 'incoming',
                    parsed_title = ?,
                    parsed_year = ?,
                    proposed_title = ?,
                    proposed_year = ?,
                    review_reason = NULL,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    clean_parsed_title,
                    clean_parsed_year,
                    clean_norm_title,
                    clean_year,
                    ts,
                    clean_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            _replace_candidate_files_in_tx(db, clean_id, clean_files, is_active=1)
            db.execute(
                """
                INSERT INTO import_plans (
                  candidate_id, staging_relpath, target_relpath,
                  normalized_title, year, provider_kind, provider_id,
                  phase, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'planned', ?)
                """,
                (
                    clean_id,
                    staging_relpath,
                    clean_target,
                    clean_norm_title,
                    clean_year,
                    clean_provider_kind,
                    clean_provider_id,
                    ts,
                ),
            )
            record = _load_candidate_with_files(db, clean_id)
            plan_row = db.execute(
                "SELECT * FROM import_plans WHERE candidate_id = ?",
                (clean_id,),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "name_collision",
            "Target or staging path conflicts with an existing plan or import.",
        ) from exc

    assert record is not None
    assert plan_row is not None
    return record, _row_to_import_plan(plan_row)


def _validate_manual_import_inputs(
    candidate_id: str,
    *,
    expected_version: int,
    title: str,
    year: int,
    current_year: int | None,
    now: str | None,
) -> tuple[str, str, int, int, str]:
    clean_id = validate_hex32_id(candidate_id)
    if type(expected_version) is not int or expected_version < 1:
        raise ValidationError(
            "invalid_version", "Expected version must be a positive integer."
        )
    if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
        raise ValidationError(
            "invalid_title", "Title must be a valid non-empty movie title."
        )
    clean_title = validate_and_normalize_library_title(title)
    if clean_title is None or len(clean_title) > MAX_TITLE_CHARS:
        raise ValidationError(
            "invalid_title", "Title must be a valid non-empty movie title."
        )
    ref_year = datetime.now(UTC).year if current_year is None else current_year
    if type(year) is not int or not (MIN_MOVIE_YEAR <= year <= ref_year + 1):
        raise ValidationError(
            "invalid_year", "Year must be between 1888 and next calendar year."
        )
    ts = utc_now() if now is None else _validate_utc_timestamp(now)
    return clean_id, clean_title, year, ref_year, ts


def _extract_review_import_members(
    candidate_id: str,
    files: Sequence[CandidateFileRecord],
) -> tuple[str, list[str]]:
    if not files:
        raise ConflictError(
            "candidate_not_importable",
            "Review candidate has no placed files to import.",
        )
    videos: list[str] = []
    subtitles: list[str] = []
    for item in files:
        parts = item.current_relpath.split("/")
        if (
            len(parts) != 3
            or parts[0] != "review"
            or parts[1] != candidate_id
            or item.sha256 is None
            or item.capture_phase != "captured"
        ):
            raise ConflictError(
                "candidate_not_importable",
                "Review candidate files are not placed in review.",
            )
        basename = validate_basename(parts[2])
        assert basename is not None
        if item.kind == "video":
            videos.append(basename)
        else:
            subtitles.append(basename)
    if len(videos) != 1:
        raise ConflictError(
            "candidate_not_importable",
            "Review candidate must contain exactly one video file to import.",
        )
    return videos[0], subtitles


def _build_manual_import_plan(
    candidate_id: str,
    files: Sequence[CandidateFileRecord],
    *,
    clean_title: str,
    year: int,
    ref_year: int,
) -> tuple[LibraryTargetPlan, list[CandidateFileInput]]:
    video_basename, subtitle_basenames = _extract_review_import_members(
        candidate_id, files
    )
    target_plan, naming_err = build_library_target(
        title=clean_title,
        year=year,
        video_basename=video_basename,
        subtitle_basenames=subtitle_basenames,
        current_year=ref_year,
    )
    if target_plan is None:
        if naming_err == "title_missing":
            raise ValidationError(
                "invalid_title", "Title must be a valid non-empty movie title."
            )
        if naming_err == "year_missing":
            raise ValidationError(
                "invalid_year", "Year must be between 1888 and next calendar year."
            )
        raise ValidationError(
            "invalid_target_name",
            "Title and year cannot produce a safe library target.",
        )
    dest_by_source = {m.source_basename: m.dest_basename for m in target_plan.members}
    planned_inputs = [
        CandidateFileInput(
            kind="video" if item.kind == "video" else "subtitle",
            current_relpath=item.current_relpath,
            source_dev=item.source_dev,
            source_ino=item.source_ino,
            size=item.size,
            mtime_ns=item.mtime_ns,
            sha256=item.sha256,
            capture_phase="source",
            source_relpath=item.current_relpath,
            dest_basename=dest_by_source[posixpath.basename(item.current_relpath)],
        )
        for item in files
    ]
    return target_plan, _validate_planned_files(planned_inputs)


def _check_review_queue_preconditions(
    db: sqlite3.Connection,
    candidate_id: str,
    expected_version: int,
) -> None:
    current = db.execute(
        "SELECT version, state, location FROM candidates WHERE id = ?",
        (candidate_id,),
    ).fetchone()
    if current is None:
        raise NotFoundError("candidate_not_found", "Candidate not found.")
    if current["version"] != expected_version:
        raise ConflictError("version_conflict", "Candidate version mismatch.")
    if current["state"] == "queued":
        raise ConflictError("already_queued", "Candidate is already queued for import.")
    if current["state"] != "review" or current["location"] != "review":
        raise ConflictError(
            "invalid_state_transition",
            "Manual import requires a candidate placed in review.",
        )
    existing_plan = db.execute(
        "SELECT 1 FROM import_plans WHERE candidate_id = ?",
        (candidate_id,),
    ).fetchone()
    if existing_plan is not None:
        raise ConflictError(
            "plan_already_exists", "Candidate already has an import plan."
        )


def queue_review_import(
    candidate_id: str,
    *,
    expected_version: int,
    title: str,
    year: int,
    current_year: int | None = None,
    now: str | None = None,
    database: Path | None = None,
) -> tuple[CandidateRecord, ImportPlanRecord]:
    """Atomically CAS-queue a placed review candidate with a complete immutable import plan.

    Performs zero filesystem work. Reuses C1's exact safe title/year validation and
    `build_library_target` naming logic; C2 remains the sole move owner.
    """
    clean_id, clean_title, clean_year, ref_year, ts = _validate_manual_import_inputs(
        candidate_id,
        expected_version=expected_version,
        title=title,
        year=year,
        current_year=current_year,
        now=now,
    )
    staging_relpath = import_staging_relpath(clean_id)

    try:
        with _tx(database, write=True) as db:
            _check_review_queue_preconditions(db, clean_id, expected_version)
            file_rows = db.execute(
                "SELECT * FROM candidate_files WHERE candidate_id = ? ORDER BY current_relpath ASC",
                (clean_id,),
            ).fetchall()
            files = tuple(_row_to_file(row) for row in file_rows)
            target_plan, planned_files = _build_manual_import_plan(
                clean_id,
                files,
                clean_title=clean_title,
                year=clean_year,
                ref_year=ref_year,
            )
            if _target_dir_claimed_in_tx(db, target_plan.target_dir_relpath):
                raise ConflictError(
                    "name_collision",
                    "Target movie directory is already claimed by an existing plan or import.",
                )
            cursor = db.execute(
                """
                UPDATE candidates
                SET state = 'queued',
                    location = 'review',
                    proposed_title = ?,
                    proposed_year = ?,
                    review_reason = NULL,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ?
                  AND version = ?
                  AND state = 'review'
                  AND location = 'review'
                """,
                (
                    target_plan.normalized_title,
                    target_plan.year,
                    ts,
                    clean_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            _replace_candidate_files_in_tx(db, clean_id, planned_files, is_active=1)
            db.execute(
                """
                INSERT INTO import_plans (
                  candidate_id, staging_relpath, target_relpath,
                  normalized_title, year, provider_kind, provider_id,
                  phase, created_at
                ) VALUES (?, ?, ?, ?, ?, 'manual', NULL, 'planned', ?)
                """,
                (
                    clean_id,
                    staging_relpath,
                    target_plan.target_relpath,
                    target_plan.normalized_title,
                    target_plan.year,
                    ts,
                ),
            )
            record = _load_candidate_with_files(db, clean_id)
            plan_row = db.execute(
                "SELECT * FROM import_plans WHERE candidate_id = ?",
                (clean_id,),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "name_collision",
            "Target or staging path conflicts with an existing plan or import.",
        ) from exc

    assert record is not None
    assert plan_row is not None
    return record, _row_to_import_plan(plan_row)


_PLAN_PHASE_ORDER: dict[str, int] = {
    phase: idx for idx, phase in enumerate(PLAN_PHASES)
}


def _row_to_import(row: sqlite3.Row) -> ImportRecord:
    return ImportRecord(
        id=row["id"],
        candidate_id=row["candidate_id"],
        target_relpath=row["target_relpath"],
        title=row["title"],
        year=row["year"],
        imported_at=row["imported_at"],
    )


def _row_to_outbox(row: sqlite3.Row) -> DeliveryOutboxRecord:
    return DeliveryOutboxRecord(
        import_id=row["import_id"],
        kind=row["kind"],
        state=row["state"],
        attempts=int(row["attempts"]),
        next_attempt_at=row["next_attempt_at"],
        last_error_code=row["last_error_code"],
        delivered_at=row["delivered_at"],
    )


def list_c2_candidates(
    *, database: Path | None = None
) -> tuple[tuple[CandidateRecord, ImportPlanRecord | None], ...]:
    """List active candidates awaiting C2 execution or recovery in deterministic priority order."""
    with _tx(database, write=False) as db:
        rows = db.execute(
            """
            SELECT id
            FROM candidates
            WHERE state IN ('publishing', 'staging', 'queued', 'blocked_space')
            ORDER BY
              CASE state
                WHEN 'publishing' THEN 0
                WHEN 'staging' THEN 1
                WHEN 'queued' THEN 2
                WHEN 'blocked_space' THEN 3
                ELSE 4
              END ASC,
              first_seen_at ASC,
              id ASC
            """
        ).fetchall()
        results: list[tuple[CandidateRecord, ImportPlanRecord | None]] = []
        for row in rows:
            cand = _load_candidate_with_files(db, row["id"])
            if cand is None:
                continue
            plan_row = db.execute(
                "SELECT * FROM import_plans WHERE candidate_id = ?",
                (cand.id,),
            ).fetchone()
            plan = _row_to_import_plan(plan_row) if plan_row is not None else None
            results.append((cand, plan))
        return tuple(results)


def list_active_staging_incoming_relpaths(*, database: Path | None = None) -> set[str]:
    """Return active `incoming/*` relpaths owned by candidates currently in `location='staging'`."""
    with _tx(database, write=False) as db:
        rows = db.execute(
            f"""
            SELECT cf.current_relpath
            FROM candidate_files cf
            JOIN candidates c ON c.id = cf.candidate_id
            WHERE cf.is_active = 1
              AND c.state IN {_ACTIVE_STATES_SQL}
              AND c.location = 'staging'
              AND cf.current_relpath LIKE 'incoming/%'
            """
        ).fetchall()
        return {str(row["current_relpath"]) for row in rows}


def record_member_captured(
    candidate_id: str,
    *,
    expected_version: int,
    source_relpath: str,
    staging_member_relpath: str,
    has_import_plan: bool,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Persist durable per-member capture progress after an atomic rename into owned staging."""
    clean_id = validate_hex32_id(candidate_id)
    clean_source = validate_relpath(source_relpath)
    clean_staging = validate_relpath(staging_member_relpath)
    if not clean_staging.startswith(".staging/"):
        raise ValidationError(
            "invalid_staging_relpath",
            "Captured member path must reside under .staging/.",
        )
    ts = utc_now() if now is None else now

    try:
        with _tx(database, write=True) as db:
            current = db.execute(
                "SELECT version, state, review_reason FROM candidates WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if current is None:
                raise NotFoundError("candidate_not_found", "Candidate not found.")
            if current["version"] != expected_version:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            if current["state"] not in ("queued", "staging", "blocked_space"):
                raise ConflictError(
                    "invalid_state_transition",
                    "Candidate state does not permit recording member capture.",
                )
            next_reason = None if has_import_plan else current["review_reason"]
            file_cursor = db.execute(
                """
                UPDATE candidate_files
                SET current_relpath = ?,
                    capture_phase = 'captured'
                WHERE candidate_id = ? AND source_relpath = ?
                """,
                (clean_staging, clean_id, clean_source),
            )
            if file_cursor.rowcount != 1:
                raise NotFoundError(
                    "member_not_found", "Planned candidate member not found."
                )
            cand_cursor = db.execute(
                """
                UPDATE candidates
                SET state = 'staging',
                    location = 'staging',
                    review_reason = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (next_reason, ts, clean_id, expected_version),
            )
            if cand_cursor.rowcount != 1:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            if has_import_plan:
                db.execute(
                    """
                    UPDATE import_plans
                    SET phase = 'capturing'
                    WHERE candidate_id = ? AND phase = 'planned'
                    """,
                    (clean_id,),
                )
            record = _load_candidate_with_files(db, clean_id)
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "active_observation_conflict",
            "Staging member path conflicts with an active candidate row.",
        ) from exc

    assert record is not None
    return record


def advance_import_plan_phase(
    candidate_id: str,
    *,
    expected_version: int,
    new_phase: str,
    new_state: str | None = None,
    now: str | None = None,
    database: Path | None = None,
) -> tuple[CandidateRecord, ImportPlanRecord]:
    """Advance an import plan monotonically (`capturing` -> `captured` -> `prepared`)."""
    clean_id = validate_hex32_id(candidate_id)
    if new_phase not in ("capturing", "captured", "prepared"):
        raise ValidationError("invalid_plan_phase", "Unsupported import plan phase.")
    if new_state is not None and new_state not in ("staging", "publishing"):
        raise ValidationError("invalid_state", "Unsupported C2 candidate state.")
    ts = utc_now() if now is None else now

    with _tx(database, write=True) as db:
        current = db.execute(
            "SELECT version, state FROM candidates WHERE id = ?",
            (clean_id,),
        ).fetchone()
        if current is None:
            raise NotFoundError("candidate_not_found", "Candidate not found.")
        if current["version"] != expected_version:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        plan_row = db.execute(
            "SELECT phase FROM import_plans WHERE candidate_id = ?",
            (clean_id,),
        ).fetchone()
        if plan_row is None:
            raise NotFoundError("plan_not_found", "Import plan not found.")
        cur_phase = str(plan_row["phase"])
        if _PLAN_PHASE_ORDER[new_phase] < _PLAN_PHASE_ORDER[cur_phase]:
            raise ConflictError(
                "invalid_phase_transition",
                "Import plan phase cannot move backward.",
            )
        target_state = current["state"] if new_state is None else new_state
        db.execute(
            "UPDATE import_plans SET phase = ? WHERE candidate_id = ?",
            (new_phase, clean_id),
        )
        cursor = db.execute(
            """
            UPDATE candidates
            SET state = ?,
                location = 'staging',
                review_reason = NULL,
                version = version + 1,
                updated_at = ?
            WHERE id = ? AND version = ?
            """,
            (target_state, ts, clean_id, expected_version),
        )
        if cursor.rowcount != 1:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        record = _load_candidate_with_files(db, clean_id)
        updated_plan = db.execute(
            "SELECT * FROM import_plans WHERE candidate_id = ?",
            (clean_id,),
        ).fetchone()

    assert record is not None
    assert updated_plan is not None
    return record, _row_to_import_plan(updated_plan)


def mark_review_plan_publishing(
    candidate_id: str,
    *,
    expected_version: int,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Record durable `publishing` state right before exclusive rename to `review/<id>`."""
    clean_id = validate_hex32_id(candidate_id)
    ts = utc_now() if now is None else now
    with _tx(database, write=True) as db:
        current = db.execute(
            "SELECT version FROM candidates WHERE id = ?",
            (clean_id,),
        ).fetchone()
        if current is None:
            raise NotFoundError("candidate_not_found", "Candidate not found.")
        if current["version"] != expected_version:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        plan_row = db.execute(
            "SELECT 1 FROM import_plans WHERE candidate_id = ?",
            (clean_id,),
        ).fetchone()
        if plan_row is not None:
            raise ConflictError(
                "plan_kind_mismatch",
                "Cannot mark an import-plan candidate as review publishing.",
            )
        cursor = db.execute(
            """
            UPDATE candidates
            SET state = 'publishing',
                location = 'staging',
                version = version + 1,
                updated_at = ?
            WHERE id = ? AND version = ?
            """,
            (ts, clean_id, expected_version),
        )
        if cursor.rowcount != 1:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        record = _load_candidate_with_files(db, clean_id)

    assert record is not None
    return record


def mark_candidate_blocked_space(
    candidate_id: str,
    *,
    expected_version: int,
    location: str,
    has_import_plan: bool,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Transition a candidate to `blocked_space`, preserving C1 review_reason on review plans."""
    clean_id = validate_hex32_id(candidate_id)
    if location not in ("incoming", "review", "staging"):
        raise ValidationError("invalid_location", "Invalid blocked_space location.")
    ts = utc_now() if now is None else now

    with _tx(database, write=True) as db:
        current = db.execute(
            "SELECT version, state, location, review_reason FROM candidates WHERE id = ?",
            (clean_id,),
        ).fetchone()
        if current is None:
            raise NotFoundError("candidate_not_found", "Candidate not found.")
        if current["version"] != expected_version:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        next_reason = (
            "space_reserve"
            if has_import_plan or current["review_reason"] is None
            else current["review_reason"]
        )
        if (
            current["state"] == "blocked_space"
            and current["location"] == location
            and current["review_reason"] == next_reason
        ):
            record = _load_candidate_with_files(db, clean_id)
            assert record is not None
            return record
        cursor = db.execute(
            """
            UPDATE candidates
            SET state = 'blocked_space',
                location = ?,
                review_reason = ?,
                version = version + 1,
                updated_at = ?
            WHERE id = ? AND version = ?
            """,
            (location, next_reason, ts, clean_id, expected_version),
        )
        if cursor.rowcount != 1:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        record = _load_candidate_with_files(db, clean_id)

    assert record is not None
    return record


def mark_c2_conflict(
    candidate_id: str,
    *,
    expected_version: int,
    location: str,
    review_reason: str,
    cancel_unstarted_plan: bool = False,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """C2 authoritative conflict transition; retains owned staging and optionally cancels unstarted plan."""
    clean_id = validate_hex32_id(candidate_id)
    if location not in CANDIDATE_LOCATIONS:
        raise ValidationError("invalid_location", "Invalid candidate location.")
    if review_reason not in REVIEW_REASONS:
        raise ValidationError("invalid_review_reason", "Invalid review reason.")
    ts = utc_now() if now is None else now

    with _tx(database, write=True) as db:
        current = db.execute(
            "SELECT version FROM candidates WHERE id = ?",
            (clean_id,),
        ).fetchone()
        if current is None:
            raise NotFoundError("candidate_not_found", "Candidate not found.")
        if current["version"] != expected_version:
            raise ConflictError("version_conflict", "Candidate version mismatch.")

        if cancel_unstarted_plan:
            captured = db.execute(
                """
                SELECT 1 FROM candidate_files
                WHERE candidate_id = ? AND capture_phase = 'captured'
                LIMIT 1
                """,
                (clean_id,),
            ).fetchone()
            plan = db.execute(
                "SELECT phase FROM import_plans WHERE candidate_id = ?",
                (clean_id,),
            ).fetchone()
            if captured is None and plan is not None and plan["phase"] == "planned":
                db.execute(
                    "DELETE FROM import_plans WHERE candidate_id = ?",
                    (clean_id,),
                )

        cursor = db.execute(
            """
            UPDATE candidates
            SET state = 'conflict',
                location = ?,
                review_reason = ?,
                version = version + 1,
                updated_at = ?
            WHERE id = ? AND version = ?
            """,
            (location, review_reason, ts, clean_id, expected_version),
        )
        if cursor.rowcount != 1:
            raise ConflictError("version_conflict", "Candidate version mismatch.")
        record = _load_candidate_with_files(db, clean_id)

    assert record is not None
    return record


def commit_import_published(
    candidate_id: str,
    *,
    expected_version: int,
    target_dir_relpath: str,
    now: str | None = None,
    database: Path | None = None,
) -> tuple[CandidateRecord, ImportRecord]:
    """Atomically commit a verified Movies publication: candidate, files, plan, import, and 2 outboxes."""
    clean_id = validate_hex32_id(candidate_id)
    clean_dir = validate_relpath(target_dir_relpath)
    ts = utc_now() if now is None else now

    try:
        with _tx(database, write=True) as db:
            current = db.execute(
                "SELECT version FROM candidates WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if current is None:
                raise NotFoundError("candidate_not_found", "Candidate not found.")
            if current["version"] != expected_version:
                raise ConflictError("version_conflict", "Candidate version mismatch.")

            plan_row = db.execute(
                "SELECT * FROM import_plans WHERE candidate_id = ?",
                (clean_id,),
            ).fetchone()
            if plan_row is None:
                raise NotFoundError("plan_not_found", "Import plan not found.")
            expected_dir = posixpath.dirname(str(plan_row["target_relpath"]))
            if expected_dir != clean_dir:
                raise ValidationError(
                    "target_mismatch",
                    "Published directory does not match durable import plan.",
                )

            db.execute(
                "UPDATE import_plans SET phase = 'published' WHERE candidate_id = ?",
                (clean_id,),
            )
            cursor = db.execute(
                """
                UPDATE candidates
                SET state = 'imported',
                    location = 'movies',
                    review_reason = NULL,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (ts, clean_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise ConflictError("version_conflict", "Candidate version mismatch.")

            file_rows = db.execute(
                """
                SELECT current_relpath, dest_basename
                FROM candidate_files
                WHERE candidate_id = ?
                ORDER BY current_relpath ASC
                """,
                (clean_id,),
            ).fetchall()
            for frow in file_rows:
                dest_name = frow["dest_basename"]
                if not dest_name:
                    raise ValidationError(
                        "incomplete_plan_member",
                        "Import plan member missing destination basename.",
                    )
                final_rel = validate_relpath(f"{clean_dir}/{dest_name}")
                db.execute(
                    """
                    UPDATE candidate_files
                    SET current_relpath = ?,
                        capture_phase = 'captured'
                    WHERE candidate_id = ? AND current_relpath = ?
                    """,
                    (final_rel, clean_id, frow["current_relpath"]),
                )

            import_id = new_id()
            db.execute(
                """
                INSERT INTO imports (
                  id, candidate_id, target_relpath, title, year, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    import_id,
                    clean_id,
                    plan_row["target_relpath"],
                    plan_row["normalized_title"],
                    plan_row["year"],
                    ts,
                ),
            )
            for outbox_kind in OUTBOX_KINDS:
                db.execute(
                    """
                    INSERT INTO delivery_outbox (
                      import_id, kind, state, attempts, next_attempt_at
                    ) VALUES (?, ?, 'pending', 0, ?)
                    """,
                    (import_id, outbox_kind, ts),
                )

            record = _load_candidate_with_files(db, clean_id)
            imp_row = db.execute(
                "SELECT * FROM imports WHERE id = ?",
                (import_id,),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "import_commit_conflict",
            "Could not commit published import due to uniqueness constraint.",
        ) from exc

    assert record is not None
    assert imp_row is not None
    return record, _row_to_import(imp_row)


def commit_review_placed(
    candidate_id: str,
    *,
    expected_version: int,
    review_dir_relpath: str,
    now: str | None = None,
    database: Path | None = None,
) -> CandidateRecord:
    """Atomically commit a verified `review/<candidate-id>` placement (`state=review, location=review`)."""
    clean_id = validate_hex32_id(candidate_id)
    clean_dir = validate_relpath(review_dir_relpath)
    if clean_dir != review_target_relpath(clean_id):
        raise ValidationError(
            "review_target_mismatch",
            "Review directory must equal review/<candidate-id>.",
        )
    ts = utc_now() if now is None else now

    try:
        with _tx(database, write=True) as db:
            current = db.execute(
                "SELECT version FROM candidates WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if current is None:
                raise NotFoundError("candidate_not_found", "Candidate not found.")
            if current["version"] != expected_version:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            plan_row = db.execute(
                "SELECT 1 FROM import_plans WHERE candidate_id = ?",
                (clean_id,),
            ).fetchone()
            if plan_row is not None:
                raise ConflictError(
                    "plan_kind_mismatch",
                    "Candidate with import plan cannot commit review placement.",
                )

            file_rows = db.execute(
                """
                SELECT current_relpath, dest_basename
                FROM candidate_files
                WHERE candidate_id = ?
                ORDER BY current_relpath ASC
                """,
                (clean_id,),
            ).fetchall()
            for frow in file_rows:
                dest_name = frow["dest_basename"]
                if not dest_name:
                    raise ValidationError(
                        "incomplete_plan_member",
                        "Review plan member missing destination basename.",
                    )
                final_rel = validate_relpath(f"{clean_dir}/{dest_name}")
                db.execute(
                    """
                    UPDATE candidate_files
                    SET current_relpath = ?,
                        capture_phase = 'captured'
                    WHERE candidate_id = ? AND current_relpath = ?
                    """,
                    (final_rel, clean_id, frow["current_relpath"]),
                )

            cursor = db.execute(
                """
                UPDATE candidates
                SET state = 'review',
                    location = 'review',
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (ts, clean_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise ConflictError("version_conflict", "Candidate version mismatch.")
            record = _load_candidate_with_files(db, clean_id)
    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            "active_observation_conflict",
            "Review placement paths conflict with an active candidate row.",
        ) from exc

    assert record is not None
    return record


def get_import_by_candidate(
    candidate_id: str, *, database: Path | None = None
) -> ImportRecord | None:
    """Fetch the completed import record for a candidate, if any."""
    clean_id = validate_hex32_id(candidate_id)
    with _tx(database, write=False) as db:
        row = db.execute(
            "SELECT * FROM imports WHERE candidate_id = ?",
            (clean_id,),
        ).fetchone()
        return _row_to_import(row) if row is not None else None


def list_delivery_outbox(
    import_id: str, *, database: Path | None = None
) -> tuple[DeliveryOutboxRecord, ...]:
    """Fetch all delivery outbox rows for a completed import ordered by kind."""
    clean_id = validate_hex32_id(import_id)
    with _tx(database, write=False) as db:
        rows = db.execute(
            "SELECT * FROM delivery_outbox WHERE import_id = ? ORDER BY kind ASC",
            (clean_id,),
        ).fetchall()
        return tuple(_row_to_outbox(row) for row in rows)


def _validate_outbox_kind(kind: str) -> str:
    if kind not in OUTBOX_KINDS:
        raise ValidationError("invalid_outbox_kind", "Invalid delivery outbox kind.")
    return kind


def _validate_utc_timestamp(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError(
            "invalid_timestamp", "Timestamp must be a UTC ISO string."
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(
            "invalid_timestamp", "Timestamp must be a valid ISO-8601 string."
        ) from exc
    if parsed.tzinfo is None:
        raise ValidationError(
            "invalid_timestamp", "Timestamp must include UTC timezone."
        )
    return (
        parsed.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def list_pending_outbox_items(
    *, database: Path | None = None
) -> tuple[PendingOutboxItem, ...]:
    """List pending outboxes belonging strictly to committed `imported` movies."""
    with _tx(database, write=False) as db:
        rows = db.execute(
            """
            SELECT
              o.import_id AS o_import_id,
              o.kind AS o_kind,
              o.state AS o_state,
              o.attempts AS o_attempts,
              o.next_attempt_at AS o_next_attempt_at,
              o.last_error_code AS o_last_error_code,
              o.delivered_at AS o_delivered_at,
              i.id AS i_id,
              i.candidate_id AS i_candidate_id,
              i.target_relpath AS i_target_relpath,
              i.title AS i_title,
              i.year AS i_year,
              i.imported_at AS i_imported_at
            FROM delivery_outbox o
            JOIN imports i ON i.id = o.import_id
            JOIN candidates c ON c.id = i.candidate_id
            WHERE o.state = 'pending'
              AND c.state = 'imported'
              AND c.location = 'movies'
              AND c.id NOT IN (SELECT candidate_id FROM media_removals)
            ORDER BY o.next_attempt_at ASC, o.import_id ASC, o.kind ASC
            """
        ).fetchall()
        candidates_cache: dict[str, CandidateRecord] = {}
        items: list[PendingOutboxItem] = []
        for row in rows:
            cid = str(row["i_candidate_id"])
            cand = candidates_cache.get(cid)
            if cand is None:
                loaded = _load_candidate_with_files(db, cid)
                if loaded is None:
                    continue
                candidates_cache[cid] = loaded
                cand = loaded
            outbox = DeliveryOutboxRecord(
                import_id=row["o_import_id"],
                kind=row["o_kind"],
                state=row["o_state"],
                attempts=int(row["o_attempts"]),
                next_attempt_at=row["o_next_attempt_at"],
                last_error_code=row["o_last_error_code"],
                delivered_at=row["o_delivered_at"],
            )
            imp = ImportRecord(
                id=row["i_id"],
                candidate_id=row["i_candidate_id"],
                target_relpath=row["i_target_relpath"],
                title=row["i_title"],
                year=row["i_year"],
                imported_at=row["i_imported_at"],
            )
            items.append(
                PendingOutboxItem(
                    outbox=outbox,
                    import_record=imp,
                    candidate=cand,
                )
            )
        return tuple(items)


def mark_outbox_delivered(
    import_id: str,
    kind: str,
    *,
    now: str | None = None,
    database: Path | None = None,
) -> DeliveryOutboxRecord:
    """Mark one pending delivery outbox row delivered atomically (separate per-kind bookkeeping)."""
    clean_id = validate_hex32_id(import_id)
    clean_kind = _validate_outbox_kind(kind)
    ts = utc_now() if now is None else _validate_utc_timestamp(now)

    with _tx(database, write=True) as db:
        cursor = db.execute(
            """
            UPDATE delivery_outbox
            SET state = 'delivered',
                attempts = attempts + 1,
                last_error_code = NULL,
                delivered_at = ?
            WHERE import_id = ? AND kind = ? AND state = 'pending'
            """,
            (ts, clean_id, clean_kind),
        )
        row = db.execute(
            "SELECT * FROM delivery_outbox WHERE import_id = ? AND kind = ?",
            (clean_id, clean_kind),
        ).fetchone()
        if row is None:
            raise NotFoundError("outbox_not_found", "Delivery outbox row not found.")
        if cursor.rowcount != 1:
            raise ConflictError(
                "outbox_already_delivered",
                "Delivery outbox row was already delivered.",
            )
        return _row_to_outbox(row)


def record_outbox_retry(
    import_id: str,
    kind: str,
    *,
    next_attempt_at: str,
    error_code: str,
    database: Path | None = None,
) -> DeliveryOutboxRecord:
    """Persist one failed delivery attempt with a bounded error code and next retry time."""
    clean_id = validate_hex32_id(import_id)
    clean_kind = _validate_outbox_kind(kind)
    clean_next = _validate_utc_timestamp(next_attempt_at)
    clean_code = validate_outbox_error_code(error_code)

    with _tx(database, write=True) as db:
        cursor = db.execute(
            """
            UPDATE delivery_outbox
            SET attempts = attempts + 1,
                next_attempt_at = ?,
                last_error_code = ?
            WHERE import_id = ? AND kind = ? AND state = 'pending'
            """,
            (clean_next, clean_code, clean_id, clean_kind),
        )
        row = db.execute(
            "SELECT * FROM delivery_outbox WHERE import_id = ? AND kind = ?",
            (clean_id, clean_kind),
        ).fetchone()
        if row is None:
            raise NotFoundError("outbox_not_found", "Delivery outbox row not found.")
        if cursor.rowcount != 1:
            raise ConflictError(
                "outbox_already_delivered",
                "Delivery outbox row was already delivered.",
            )
        return _row_to_outbox(row)


def status_summary(*, database: Path | None = None) -> StorageStatusSummary:
    """Read bounded candidate state counts and oldest pending delivery timestamp."""
    counts = {state: 0 for state in CANDIDATE_STATES}
    with _tx(database, write=False) as db:
        for row in db.execute(
            "SELECT state, COUNT(*) AS count FROM candidates GROUP BY state"
        ).fetchall():
            if row["state"] in counts:
                counts[row["state"]] = int(row["count"])
        outbox_row = db.execute(
            """
            SELECT COUNT(*) AS pending_count, MIN(next_attempt_at) AS oldest_pending_at
            FROM delivery_outbox
            WHERE state = 'pending'
            """
        ).fetchone()
    pending_count = int(outbox_row["pending_count"]) if outbox_row is not None else 0
    oldest = outbox_row["oldest_pending_at"] if outbox_row is not None else None
    return StorageStatusSummary(
        candidate_counts=counts,
        pending_deliveries=pending_count,
        oldest_pending_delivery_at=oldest,
    )


def _load_candidate_detail_in_tx(
    db: sqlite3.Connection, candidate: CandidateRecord
) -> CandidateDetailRecord:
    plan_row = db.execute(
        "SELECT * FROM import_plans WHERE candidate_id = ?",
        (candidate.id,),
    ).fetchone()
    plan = _row_to_import_plan(plan_row) if plan_row is not None else None

    imp_row = db.execute(
        "SELECT * FROM imports WHERE candidate_id = ?",
        (candidate.id,),
    ).fetchone()
    import_record = _row_to_import(imp_row) if imp_row is not None else None

    deliveries: tuple[DeliveryOutboxRecord, ...] = ()
    if import_record is not None:
        outbox_rows = db.execute(
            "SELECT * FROM delivery_outbox WHERE import_id = ? ORDER BY kind ASC",
            (import_record.id,),
        ).fetchall()
        deliveries = tuple(_row_to_outbox(row) for row in outbox_rows)

    return CandidateDetailRecord(
        candidate=candidate,
        plan=plan,
        import_record=import_record,
        deliveries=deliveries,
    )


def get_candidate_detail(
    candidate_id: str, *, database: Path | None = None
) -> CandidateDetailRecord:
    """Fetch one candidate with its files, optional plan, import record, and deliveries."""
    clean_id = validate_hex32_id(candidate_id)
    with _tx(database, write=False) as db:
        cand = _load_candidate_with_files(db, clean_id)
        if cand is None:
            raise NotFoundError("candidate_not_found", "Candidate not found.")
        return _load_candidate_detail_in_tx(db, cand)


def list_candidates_page(
    *,
    states: Sequence[str] | None = None,
    limit: int = DEFAULT_CANDIDATE_LIST_LIMIT,
    offset: int = 0,
    database: Path | None = None,
) -> CandidateListPage:
    """List a bounded page of candidates matching `states`, newest updated first."""
    clean_limit, clean_offset = validate_list_bounds(limit, offset)
    clean_states = (
        ACTIONABLE_CANDIDATE_STATES if states is None else tuple(dict.fromkeys(states))
    )
    if not clean_states or any(s not in CANDIDATE_STATES for s in clean_states):
        raise ValidationError(
            "invalid_state_filter",
            "State filter must contain recognized candidate states.",
        )

    placeholders = ", ".join("?" for _ in clean_states)
    with _tx(database, write=False) as db:
        total_row = db.execute(
            f"SELECT COUNT(*) AS total FROM candidates WHERE state IN ({placeholders})",
            clean_states,
        ).fetchone()
        total = int(total_row["total"]) if total_row is not None else 0
        rows = db.execute(
            f"""
            SELECT id FROM candidates
            WHERE state IN ({placeholders})
            ORDER BY updated_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*clean_states, clean_limit, clean_offset),
        ).fetchall()
        items: list[CandidateDetailRecord] = []
        for row in rows:
            cand = _load_candidate_with_files(db, row["id"])
            if cand is not None:
                items.append(_load_candidate_detail_in_tx(db, cand))

    return CandidateListPage(
        items=tuple(items),
        total=total,
        limit=clean_limit,
        offset=clean_offset,
        states=clean_states,
    )


REVIEW_SECTION_STATES: tuple[str, ...] = ("review", "conflict", "failed")
LIBRARY_SECTION_STATES: tuple[str, ...] = tuple(
    s for s in CANDIDATE_STATES if s not in REVIEW_SECTION_STATES
)


@dataclass(frozen=True, slots=True)
class WaitingUpload:
    """A completed browser upload in `incoming/` that C1 has not discovered yet, with
    its removal hold (`pending`, `conflict`, or None)."""

    id: str
    name: str
    size: int
    removal: str | None


UPLOAD_CANDIDATE_MATCH = (
    "f.kind = 'video' AND f.source_dev = w.volume_dev AND f.source_ino = w.file_ino"
    " AND f.size = w.size AND f.mtime_ns = w.mtime_ns"
)
"""The one rule tying a published upload `w` to C1's candidate file `f`: the exact file
identity recorded before the rename. No time bound, so C1 may observe it at any time."""


def renamed_upload_name(
    basename: str,
    identity: tuple[int, int, int, int],
    *,
    database: Path | None = None,
) -> str | None:
    """The name a browser upload was sent under, when publication renamed it.

    Only for the exact file the journal published to `basename` under another name
    (a collision name), proven by its recorded (dev, ino, size, mtime_ns); else None.
    """
    with _tx(database) as db:
        row = db.execute(
            "SELECT name FROM web_uploads WHERE phase IN ('publishing', 'complete')"
            " AND final_leaf = ? AND final_leaf <> name AND volume_dev = ?"
            " AND file_ino = ? AND size = ? AND mtime_ns = ?",
            (basename, *identity),
        ).fetchone()
    return None if row is None else str(row["name"])


_WAITING_KEYS = (
    " UNION ALL SELECT w.updated_at, w.id, 'upload' FROM web_uploads w"
    " WHERE w.phase = 'complete' AND w.expires_at > ? AND w.candidate_id IS NULL"
    " AND NOT EXISTS (SELECT 1 FROM candidate_files f WHERE "
    + UPLOAD_CANDIDATE_MATCH
    + ")"
)
"""Completed uploads (for their display window) with no candidate of that identity: once
C1 makes that candidate, the candidate row takes the upload's place."""


def list_library_section(
    states: tuple[str, ...],
    *,
    after: tuple[str, str] | None,
    limit: int,
    link_root: str | None,
    uploads_at: str | None = None,
    database: Path | None = None,
) -> tuple[
    list[tuple[CandidateDetailRecord, str | None, str | None] | WaitingUpload],
    tuple[str, str] | None,
]:
    """Keyset page (newest first by immutable first-seen time, then id) with link item ids.

    Returns `(rows, next_after)`; each candidate row carries the cached native Jellyfin
    item id found under the media root `link_root` (None for a link cached under
    another root, or none at all) and its removal hold (`pending`, `conflict`, or
    None); a waiting upload carries its hold too. `uploads_at` (an ISO time) merges
    completed uploads still waiting for C1
    at that time into the same keyset (by their completion time). `next_after` is
    `(time, id)` of the last row when more exist.
    """
    marks = ", ".join("?" for _ in states)
    params: list[object] = list(states)
    keys = f"SELECT first_seen_at AS k, id, 'candidate' AS kind FROM candidates WHERE state IN ({marks})"
    if uploads_at is not None:
        keys += _WAITING_KEYS
        params.append(uploads_at)
    where = ""
    if after is not None:
        where = " WHERE k < ? OR (k = ? AND id < ?)"
        params += [after[0], after[0], after[1]]
    rows: list[
        tuple[CandidateDetailRecord, str | None, str | None] | WaitingUpload
    ] = []
    with _tx(database) as db:
        page = db.execute(
            f"SELECT k, id, kind FROM ({keys}){where} ORDER BY k DESC, id DESC LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
        last: tuple[str, str] | None = None
        for key in page[:limit]:
            hold = db.execute(
                "SELECT conflict FROM media_removals WHERE candidate_id = ?",
                (key["id"],),
            ).fetchone()
            removal = None if hold is None else ("conflict" if hold[0] else "pending")
            if key["kind"] == "upload":
                up = db.execute(
                    "SELECT final_leaf, size FROM web_uploads WHERE id = ?",
                    (key["id"],),
                ).fetchone()
                if up is not None:
                    rows.append(
                        WaitingUpload(key["id"], up["final_leaf"], up["size"], removal)
                    )
                    last = (key["k"], key["id"])
                continue
            cand = _load_candidate_with_files(db, key["id"])
            if cand is None:
                continue
            detail = _load_candidate_detail_in_tx(db, cand)
            item_id = None
            if detail.import_record is not None:
                link = db.execute(
                    "SELECT item_id FROM media_links"
                    " WHERE import_id = ? AND media_root = ?",
                    (detail.import_record.id, link_root),
                ).fetchone()
                item_id = None if link is None else link["item_id"]
            rows.append((detail, item_id, removal))
            last = (key["k"], key["id"])
    next_after = last if len(page) > limit and last is not None else None
    return rows, next_after
