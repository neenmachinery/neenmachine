"""Confirmed permanent removal of library (imported) and placed review groups.

```text
confirm + CAS ──→ claimed ──[exclusive dir move to private slot + sync + full verify]
                                   ↓
                       captured (durable unlink authority)
                                   ↓
             unlink verified leaves + sync ──→ rmdir slot + sync
                                   ↓
     one transaction: import, candidate and intent gone (+ published-only dirty mark)
```

Authority: a `media_removals` row is the hold. From claim to final commit it keeps
the candidate and its member identities out of C1 (incoming scans and review
verification), both C2 passes, the manual queue, C3 and the link job. Only the
`captured` phase may unlink, and only inside the recorded private slot under
`.staging/.web-removals/` on the recorded volume; nothing ever unlinks a public path.
Anything that does not match the recorded manifest exactly (extra, missing in
`claimed`, substituted, symlink, hardlink, wrong volume) is a permanent conflict: the
bytes are kept (put back with no-replace when they were moved), the hold stays, and
an operator resolves it offline.

All steps run under the reconcile lock in a worker thread. Required syncs are strict.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import sqlite3
import stat
import threading
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from . import storage
from .config import MediaConfig
from .discovery import Holds
from .fs import MediaFilesystem, PosixMediaFilesystem
from .importer import _source_entry
from .jellyfin import JellyfinClient
from .model import (
    CandidateDetailRecord,
    CandidateFileRecord,
    ConflictError,
    MediaError,
    NotFoundError,
    ValidationError,
    validate_basename,
    validate_hex32_id,
    validate_relpath,
    validate_sha256,
)
from .mount import MountGuard, VerifiedMount
from .outbox import RandomFn, compute_next_attempt_at

logger = logging.getLogger("nm_core.media")

PRIVATE_DIR = ".web-removals"
GATE_WAIT_SECONDS = 2.0
_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW

MountGuardFactory = Callable[[MediaConfig], MountGuard]


def _busy() -> MediaError:
    return MediaError(
        "item_busy", "This item is being processed. Try again.", status=409
    )


def _changed() -> MediaError:
    return MediaError(
        "media_changed", "The files changed on disk and were kept.", status=409
    )


def _pending() -> MediaError:
    return MediaError(
        "removal_pending", "Removal didn't finish. Try again.", status=503
    )


def _unavailable() -> MediaError:
    return MediaError(
        "media_unavailable", "Media storage is not available.", status=503
    )


class _Conflict(Exception):
    """Permanent: the on-disk state is not the recorded one. Keep bytes and the hold."""


class _Retry(Exception):
    """Transient: retry later under the same intent."""


@dataclass(frozen=True, slots=True)
class Member:
    name: str
    dev: int
    ino: int
    size: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True, slots=True)
class Intent:
    candidate_id: str
    slot: str
    phase: str
    conflict: bool
    confirmed_version: int
    published: bool
    volume_dev: int
    private_ino: int
    parent_ino: int
    source_leaf: str
    dir_ino: int
    members: tuple[Member, ...]

    @property
    def parent(self) -> str:
        return "Movies" if self.published else "review"


@dataclass(frozen=True, slots=True)
class Source:
    """Where a removable group lives: `<parent>/<leaf>/` with exactly `members`."""

    parent: str
    leaf: str
    members: tuple[Member, ...]
    published: bool


def settled_area(state: object, location: object, capture_phase: object) -> str | None:
    """The one settled-member rule: the tree area of a captured member of a published
    import (`Movies`) or a placed review group (`review`); None for any other row."""
    if capture_phase != "captured":
        return None
    if (state, location) == ("imported", "movies"):
        return "Movies"
    if (state, location) == ("review", "review"):
        return "review"
    return None


_LOCATION_AREAS = {"incoming": "incoming", "review": "review", "movies": "Movies"}
# The tree areas a recorded source path may name.
SOURCE_AREAS = frozenset({"incoming", "review"})


def member_areas(
    file: CandidateFileRecord, state: object, location: object
) -> frozenset[str]:
    """The tree areas a candidate file's current path may name, from its durable
    state alone (capture phase, the candidate's state and location, its recorded
    source), never from where it is on disk: a crash between a rename and its commit
    leaves the recorded path, which stays valid.

    A settled member is in its settled area. Any other captured member is in owned
    staging, or still in the area of the location a failed publish or review
    verification left (`movies`, `review`). An uncaptured member is in its source
    area: `incoming/<name>` or `review/<candidate>/<name>` (the importer's source
    rule), or, before a plan records a source, the candidate's location. Raises
    `ValidationError` (an invalid record) for anything else."""
    settled = settled_area(state, location, file.capture_phase)
    if settled is not None:
        return frozenset({settled})
    if file.capture_phase == "captured":
        if location in ("review", "movies"):
            return frozenset({".staging", _LOCATION_AREAS[location]})  # type: ignore[index]
        return frozenset({".staging"})
    if file.capture_phase == "source":
        if file.source_relpath is None:
            if location in ("incoming", "review"):
                return frozenset({_LOCATION_AREAS[location]})  # type: ignore[index]
        else:
            recorded_relpath(file.source_relpath, SOURCE_AREAS)
            entry = _source_entry(file, file.candidate_id)
            if entry is not None:
                return frozenset({entry[0]})
    raise ValidationError("invalid_relpath", "Recorded path is outside its area.")


def removable(detail: CandidateDetailRecord) -> Source | None:
    """DB-only eligibility: a settled published import or a placed review group.

    Every member is settled in one area (`settled_area`). Published groups also need
    the settled import and its published plan (their rows are inactive); review
    groups have no plan. Every member must sit directly in one flat directory with a
    recorded identity and SHA-256.
    """
    cand = detail.candidate
    areas = {
        settled_area(cand.state, cand.location, f.capture_phase) for f in cand.files
    }
    if len(areas) != 1 or None in areas:
        return None
    (parent,) = areas
    assert parent is not None
    published = parent == "Movies"
    plan = detail.plan
    if published:
        if detail.import_record is None or plan is None or plan.phase != "published":
            return None
    elif plan is not None:
        return None
    leaf: str | None = None
    members: list[Member] = []
    for f in cand.files:
        try:
            parts = recorded_relpath(f.current_relpath, (parent,))
            ident = recorded_identity(f.source_dev, f.source_ino, f.size, f.mtime_ns)
        except ValidationError:
            return None
        if (
            len(parts) != 3
            or f.sha256 is None
            or (leaf is not None and parts[1] != leaf)
        ):
            return None
        leaf = parts[1]
        members.append(Member(parts[2], *ident, f.sha256))
    assert leaf is not None
    if not published and leaf != cand.id:
        return None
    return Source(parent, leaf, tuple(members), published)


def settled_roster(db: sqlite3.Connection, candidate_id: str) -> Source | None:
    """One candidate's settled roster read on `db` (rows as `sqlite3.Row`): `removable`
    over its current rows, or None when it is not a settled group. Claim and the
    shared intent reader (live holds, replay, and restore) read it the same way.
    Raises ValueError or TypeError on a row the record loaders cannot read."""
    cand = storage._load_candidate_with_files(db, candidate_id)
    if cand is None:
        return None
    return removable(storage._load_candidate_detail_in_tx(db, cand))


# --- journal -----------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


class MalformedIntent(ValueError):
    """A journal row (or its members) that fails validation: which bytes it holds is
    unknown, so every reader fails closed (the row and its hold stay)."""


def recorded_identity(
    dev: object, ino: object, size: object, mtime_ns: object
) -> tuple[int, int, int, int]:
    """The one check for a file identity read from any media DB (removal members,
    settled and unfinished candidate files): four non-negative SQLite integers.

    A column's affinity does not make it an integer: a text or real value survives
    in an `INTEGER` column, and never compares equal to a `stat` result. Raises
    `ValidationError`; callers treat it as an invalid record and fail closed."""
    values = (dev, ino, size, mtime_ns)
    if all(type(v) is int and v >= 0 for v in values):
        return (dev, ino, size, mtime_ns)  # type: ignore[return-value]
    raise ValidationError("invalid_identity", "Recorded file identity is invalid.")


TREE_AREAS = frozenset({"incoming", "review", "Movies", ".staging"})


def recorded_relpath(value: object, areas: Collection[str]) -> list[str]:
    """The one check for a path read from any media DB: a normalized root-relative
    UTF-8 path (no `..`, `.`, empty segment, control character, or backslash) inside one
    of the tree `areas` (subsets of `TREE_AREAS`) its column allows, below the area
    itself. Returns its segments; raises `ValidationError` (an invalid record)."""
    if not isinstance(value, str):
        raise ValidationError("invalid_relpath", "Recorded path is invalid.")
    try:
        value.encode("utf-8")  # a lossless read keeps bytes that are not UTF-8
    except UnicodeEncodeError:
        raise ValidationError("invalid_relpath", "Recorded path is invalid.") from None
    parts = validate_relpath(value).split("/")
    if len(parts) < 2 or parts[0] not in areas:
        raise ValidationError("invalid_relpath", "Recorded path is outside its area.")
    return parts


def roster_digest(parent: str, leaf: str, members: Iterable[Member]) -> str:
    """SHA-256 over the sorted `<parent>/<leaf>/<name>`, identity, and content hash
    of every member: frozen on the intent at claim, recomputed by every reader."""
    lines = sorted(
        f"{parent}/{leaf}/{m.name}\0{m.dev}\0{m.ino}\0{m.size}\0{m.mtime_ns}"
        f"\0{m.sha256}"
        for m in members
    )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _count(value: object) -> int:
    """A non-negative SQLite integer field of an intent (version, device, inode)."""
    if type(value) is not int or value < 0:
        raise MalformedIntent
    return value


def _name(value: object) -> str:
    if not isinstance(value, str):
        raise MalformedIntent
    try:
        validate_basename(value)
    except ValidationError:
        raise MalformedIntent from None
    return value


def _member(r: sqlite3.Row) -> Member:
    try:
        dev, ino, size, mtime_ns = recorded_identity(
            r["dev"], r["ino"], r["size"], r["mtime_ns"]
        )
        if r["sha256"] is None or validate_sha256(r["sha256"]) is None:
            raise MalformedIntent
    except ValidationError:
        raise MalformedIntent from None
    return Member(_name(r["name"]), dev, ino, size, mtime_ns, r["sha256"])


def _intent(db: sqlite3.Connection, r: sqlite3.Row) -> Intent:
    """Decode one journal row and its typed members; MalformedIntent if any field is
    invalid, or the members are not the one roster (`_roster`)."""
    members = tuple(
        _member(m)
        for m in db.execute(
            "SELECT * FROM media_removal_members WHERE candidate_id = ?"
            " ORDER BY ordinal",
            (r["candidate_id"],),
        ).fetchall()
    )
    if (
        not members
        or r["phase"] not in ("claimed", "captured")
        or r["conflict"] not in (0, 1)
        or r["published"] not in (0, 1)
    ):
        raise MalformedIntent
    try:
        validate_hex32_id(r["slot"])
        validate_hex32_id(r["candidate_id"])
    except ValidationError:
        raise MalformedIntent from None
    intent = Intent(
        candidate_id=r["candidate_id"],
        slot=r["slot"],
        phase=r["phase"],
        conflict=bool(r["conflict"]),
        confirmed_version=_count(r["confirmed_version"]),
        published=bool(r["published"]),
        volume_dev=_count(r["volume_dev"]),
        private_ino=_count(r["private_ino"]),
        parent_ino=_count(r["parent_ino"]),
        source_leaf=_name(r["source_leaf"]),
        dir_ino=_count(r["dir_ino"]),
        members=members,
    )
    _roster(db, intent, _count(r["member_count"]), r["roster_sha256"])
    return intent


def _roster(db: sqlite3.Connection, intent: Intent, count: int, digest: object) -> None:
    """One roster per removal. The member rows must be exactly the set the intent
    froze at claim (its count and digest), and, while the candidate still exists, the
    settled roster it records now (`settled_roster`: same kind, leaf, and members). A
    lost, added, or changed row on either side, or a candidate that no longer records
    a settled group, is MalformedIntent: the reader fails closed."""
    try:
        for m in intent.members:
            recorded_relpath(
                f"{intent.parent}/{intent.source_leaf}/{m.name}", (intent.parent,)
            )
    except ValidationError:
        raise MalformedIntent from None
    if count != len(intent.members) or digest != roster_digest(
        intent.parent, intent.source_leaf, intent.members
    ):
        raise MalformedIntent
    if (
        db.execute(
            "SELECT 1 FROM candidates WHERE id = ?", (intent.candidate_id,)
        ).fetchone()
        is None
    ):
        return
    try:
        source = settled_roster(db, intent.candidate_id)
    except ValueError, TypeError:
        raise MalformedIntent from None
    if (
        source is None
        or (source.published, source.leaf) != (intent.published, intent.source_leaf)
        or Counter(source.members) != Counter(intent.members)
    ):
        raise MalformedIntent


def _insert_members(db: sqlite3.Connection, intent: Intent) -> None:
    db.executemany(
        "INSERT INTO media_removal_members (candidate_id, ordinal, name, dev, ino,"
        " size, mtime_ns, sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (intent.candidate_id, i, m.name, m.dev, m.ino, m.size, m.mtime_ns, m.sha256)
            for i, m in enumerate(intent.members)
        ],
    )


def read_intents(db: sqlite3.Connection) -> list[Intent]:
    """Every removal intent; the caller's connection must use `sqlite3.Row`."""
    return [
        _intent(db, r)
        for r in db.execute(
            "SELECT * FROM media_removals ORDER BY created_at, candidate_id"
        ).fetchall()
    ]


def read_holds(*, database: Path | None) -> Holds | None:
    """The removal hold view: member identities of every unresolved removal.

    Read inside the reconcile gate by C1, both C2 passes, the manual queue, and a new
    removal, so each leaves a group alone from claim until the final commit. None when
    the journal cannot be read or a row is malformed; the caller then mutates nothing
    in that scope.
    """
    try:
        with storage._tx(database) as db:
            intents = read_intents(db)
    except sqlite3.Error:
        logger.warning("media: removal_journal_unreadable")
        return None
    except MalformedIntent:
        logger.warning("media: removal_journal_malformed")
        return None
    return Holds(
        identities=frozenset((m.dev, m.ino) for i in intents for m in i.members)
    )


def _upload_publishing(db: sqlite3.Connection, members: Iterable[Member]) -> bool:
    """A browser upload still settling a member's identity (`publishing`) owns it.

    Its settle proves the outcome by finding that identity in `incoming/` or in a C1
    candidate; removing the file first would turn a done upload into `outcome_unknown`.
    Read in the claim's write transaction, so the check and the intent commit together.
    """
    return any(
        db.execute(
            "SELECT 1 FROM web_uploads WHERE phase = 'publishing'"
            " AND volume_dev = ? AND file_ino = ?",
            (m.dev, m.ino),
        ).fetchone()
        is not None
        for m in members
    )


def mark_library_dirty(db: sqlite3.Connection, now: str) -> None:
    """Bump the refresh generation inside the caller's transaction and make it due."""
    db.execute(
        "INSERT INTO library_dirty (id, generation, pending, due_at, attempts)"
        " VALUES (1, 1, 1, ?, 0) ON CONFLICT (id) DO UPDATE SET"
        " generation = generation + 1, pending = 1, due_at = excluded.due_at,"
        " attempts = 0, last_error = NULL",
        (now,),
    )


# --- filesystem -------------------------------------------------------------------


def _open_private(mount: VerifiedMount, *, create: bool) -> int:
    """Open the private slot directory. The claim path (`create`) makes it when missing
    and syncs `.staging` every time, even when it already exists: an earlier claim whose
    first parent sync failed after `mkdir` left an entry that may not be durable yet."""
    staging_fd = mount.child_fds[".staging"]
    if create:
        try:
            os.mkdir(PRIVATE_DIR, 0o700, dir_fd=staging_fd)
        except FileExistsError:
            pass
    try:
        fd = os.open(PRIVATE_DIR, _O_DIR, dir_fd=staging_fd)
    except FileNotFoundError:
        raise _Conflict from None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_dev != mount.root_dev
            or stat.S_IMODE(st.st_mode) != 0o700
        ):
            raise _Conflict
        if create:
            os.fsync(staging_fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _same_dir(st: os.stat_result | None, intent: Intent) -> bool:
    return (
        st is not None
        and stat.S_ISDIR(st.st_mode)
        and (st.st_dev, st.st_ino) == (intent.volume_dev, intent.dir_ino)
    )


def _same_file(st: os.stat_result | None, m: Member) -> bool:
    return (
        st is not None
        and stat.S_ISREG(st.st_mode)
        and st.st_nlink == 1
        and (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        == (m.dev, m.ino, m.size, m.mtime_ns)
    )


class Removals:
    """Blocking removal steps; every public entry point holds the reconcile lock."""

    def __init__(
        self,
        *,
        config_loader: Callable[[], MediaConfig],
        mount_guard_factory: MountGuardFactory,
        database: Path | None,
        reconcile: threading.Lock,
        fs: MediaFilesystem | None = None,
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._cfg = config_loader
        self._guards = mount_guard_factory
        self._db = database
        self._lock = reconcile
        self._fs: MediaFilesystem = PosixMediaFilesystem() if fs is None else fs
        self._now = now_fn

    # --- DELETE -----------------------------------------------------------------------

    def remove(self, candidate_id: str, expected_version: int) -> None:
        """Delete the group's bytes and record; returns once both are gone."""
        if not self._lock.acquire(timeout=GATE_WAIT_SECONDS):
            raise _busy()
        try:
            self._remove_locked(candidate_id, expected_version)
        finally:
            self._lock.release()

    def _remove_locked(self, candidate_id: str, expected_version: int) -> None:
        try:
            with storage._tx(self._db) as db:
                row = db.execute(
                    "SELECT * FROM media_removals WHERE candidate_id = ?",
                    (candidate_id,),
                ).fetchone()
                existing = None if row is None else _intent(db, row)
            if existing is not None:
                # Only the confirmed version settles its own intent.
                if existing.confirmed_version != expected_version:
                    raise ConflictError("version_conflict", "This item changed.")
                if existing.conflict:
                    raise _changed()
                self._settle(existing)
                return
            try:
                detail = storage.get_candidate_detail(candidate_id, database=self._db)
            except NotFoundError:
                return  # already removed; ids are never reused
        except sqlite3.Error:
            raise _unavailable() from None
        except MalformedIntent:
            logger.warning("media: removal_journal_malformed")
            raise _unavailable() from None
        if detail.candidate.version != expected_version:
            raise ConflictError("version_conflict", "This item changed.")
        source = removable(detail)
        if source is None:
            raise _busy()
        # The hold view, read inside the gate: another removal's members are left alone.
        holds = read_holds(database=self._db)
        if holds is None:
            raise _unavailable()
        if holds.covers(detail.candidate.files):
            raise _busy()

        result, mount = self._guards(self._cfg()).open_verified()
        if not result.ok or mount is None:
            raise _unavailable()
        with mount:
            parent_fd = mount.child_fds[source.parent]
            try:
                dir_ino = self._verify_dir(
                    parent_fd, source.leaf, source.members, dev=mount.root_dev
                )
            except _Conflict:
                raise _changed() from None
            except OSError:
                raise _unavailable() from None
            try:
                private_fd = _open_private(mount, create=True)
            except _Conflict, OSError:
                raise _unavailable() from None
            try:
                now = _iso(self._now())
                intent = Intent(
                    candidate_id=candidate_id,
                    slot=storage.new_id(),
                    phase="claimed",
                    conflict=False,
                    confirmed_version=expected_version,
                    published=source.published,
                    volume_dev=mount.root_dev,
                    private_ino=os.fstat(private_fd).st_ino,
                    parent_ino=os.fstat(parent_fd).st_ino,
                    source_leaf=source.leaf,
                    dir_ino=dir_ino,
                    members=source.members,
                )
                self._claim(intent, source, now)
                self._run(intent, mount, private_fd, fresh=True)
            finally:
                os.close(private_fd)
        logger.info("media: removed published=%d", int(source.published))

    def _claim(self, intent: Intent, source: Source, now: str) -> None:
        try:
            with storage._tx(self._db, write=True) as db:
                cur = db.execute(
                    "SELECT version FROM candidates WHERE id = ?",
                    (intent.candidate_id,),
                ).fetchone()
                if (
                    cur is None
                    or cur["version"] != intent.confirmed_version
                    or settled_roster(db, intent.candidate_id) != source
                ):
                    raise ConflictError("version_conflict", "This item changed.")
                if _upload_publishing(db, intent.members):
                    raise _busy()
                db.execute(
                    "INSERT INTO media_removals (candidate_id, slot, phase,"
                    " confirmed_version, published, volume_dev, private_ino,"
                    " parent_ino, source_leaf, dir_ino, member_count, roster_sha256,"
                    " created_at, updated_at)"
                    " VALUES (?, ?, 'claimed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        intent.candidate_id,
                        intent.slot,
                        intent.confirmed_version,
                        int(intent.published),
                        intent.volume_dev,
                        intent.private_ino,
                        intent.parent_ino,
                        intent.source_leaf,
                        intent.dir_ino,
                        len(intent.members),
                        roster_digest(
                            intent.parent, intent.source_leaf, intent.members
                        ),
                        now,
                        now,
                    ),
                )
                _insert_members(db, intent)
        except sqlite3.IntegrityError:
            raise _busy() from None
        except ValueError, TypeError:
            raise _unavailable() from None  # a row the record loaders cannot read
        except sqlite3.Error:
            # Commit outcome unknown: a later DELETE or reconcile pass settles it.
            raise _pending() from None

    # --- replay -----------------------------------------------------------------------

    def replay_pass(self) -> None:
        """Reconcile lock held: drive unfinished intents read inside it.

        An unreadable or malformed journal is logged only; the hold view then reads
        None and the pass mutates nothing in C1 or C2.
        """
        try:
            with storage._tx(self._db) as db:
                intents = read_intents(db)
        except sqlite3.Error:
            logger.warning("media: removal_journal_unreadable")
            return
        except MalformedIntent:
            logger.warning("media: removal_journal_malformed")
            return
        for intent in intents:
            if intent.conflict:
                continue
            try:
                self._settle(intent)
            except MediaError as exc:
                logger.warning("media: removal_replay code=%s", exc.code)

    def _settle(self, intent: Intent) -> None:
        """Replay a durable intent (never a fresh claim)."""
        result, mount = self._guards(self._cfg()).open_verified()
        if not result.ok or mount is None:
            raise _pending()
        with mount:
            if mount.root_dev != intent.volume_dev:
                raise _pending()  # never act on another volume
            try:
                private_fd = _open_private(mount, create=False)
            except _Conflict:
                self._mark_conflict(intent)
                raise _changed() from None
            except OSError:
                raise _pending() from None
            try:
                self._run(intent, mount, private_fd, fresh=False)
            finally:
                os.close(private_fd)

    # --- state machine ----------------------------------------------------------------

    def _run(
        self, intent: Intent, mount: VerifiedMount, private_fd: int, *, fresh: bool
    ) -> None:
        try:
            if os.fstat(private_fd).st_ino != intent.private_ino:
                raise _Conflict
            parent_fd = mount.child_fds[intent.parent]
            if os.fstat(parent_fd).st_ino != intent.parent_ino:
                raise _Conflict
            if intent.phase == "claimed":
                self._capture(intent, parent_fd, private_fd, fresh=fresh)
                intent = self._commit_captured(intent)
            self._purge(intent, parent_fd, private_fd, fresh=fresh)
            self._commit_removed(intent)
        except _Conflict:
            self._mark_conflict(intent)
            raise _changed() from None
        except (_Retry, OSError, sqlite3.Error) as exc:
            logger.warning("media: removal_retry error_type=%s", type(exc).__name__)
            raise _pending() from None

    def _capture(
        self, intent: Intent, parent_fd: int, private_fd: int, *, fresh: bool
    ) -> None:
        """Move the exact source directory into the private slot and verify it there."""
        slot = self._fs.lstat_entry(private_fd, intent.slot)
        if slot is None:
            source = self._fs.lstat_entry(parent_fd, intent.source_leaf)
            if not _same_dir(source, intent):
                raise _Conflict  # neither copy: not proof of anything
            if not fresh:
                self._verify_dir(
                    parent_fd, intent.source_leaf, intent.members, dev=intent.volume_dev
                )
            self._fs.rename_exclusive(
                parent_fd, intent.source_leaf, private_fd, intent.slot
            )
            slot = self._fs.lstat_entry(private_fd, intent.slot)
        os.fsync(parent_fd)
        os.fsync(private_fd)
        try:
            if not _same_dir(slot, intent):
                raise _Conflict
            self._verify_dir(
                private_fd, intent.slot, intent.members, dev=intent.volume_dev
            )
        except _Conflict:
            self._put_back(intent, parent_fd, private_fd)
            raise

    def _put_back(self, intent: Intent, parent_fd: int, private_fd: int) -> None:
        """A wrong or changed object in the slot goes back with no-replace, else stays."""
        if self._fs.lstat_entry(private_fd, intent.slot) is None:
            return
        try:
            self._fs.rename_exclusive(
                private_fd, intent.slot, parent_fd, intent.source_leaf
            )
            os.fsync(private_fd)
            os.fsync(parent_fd)
        except OSError:
            logger.warning("media: removal_conflict_kept_private")

    def _purge(
        self, intent: Intent, parent_fd: int, private_fd: int, *, fresh: bool
    ) -> None:
        """Unlink the verified members inside the private slot, then the empty slot."""
        slot = self._fs.lstat_entry(private_fd, intent.slot)
        if slot is None:
            # Success evidence only in `captured`, unless the owned dir came back.
            if _same_dir(self._fs.lstat_entry(parent_fd, intent.source_leaf), intent):
                raise _Conflict
            os.fsync(private_fd)
            return
        if not _same_dir(slot, intent):
            raise _Conflict
        slot_fd, _st = self._fs.open_dir_nofollow(
            private_fd, intent.slot, expected_dev=intent.volume_dev
        )
        try:
            if os.fstat(slot_fd).st_ino != intent.dir_ino:
                raise _Conflict
            entries = set(self._fs.list_dir(slot_fd))
            by_name = {m.name: m for m in intent.members}
            if not entries <= by_name.keys():
                raise _Conflict
            remaining = [by_name[n] for n in sorted(entries)]
            # Verify every remaining member before touching any.
            for m in remaining:
                if not _same_file(self._fs.lstat_entry(slot_fd, m.name), m):
                    raise _Conflict
                if not fresh:
                    self._verify_file(slot_fd, m)
            for m in remaining:
                if not _same_file(self._fs.lstat_entry(slot_fd, m.name), m):
                    raise _Conflict
                os.unlink(m.name, dir_fd=slot_fd)
            os.fsync(slot_fd)
            if self._fs.list_dir(slot_fd):
                raise _Conflict
        finally:
            os.close(slot_fd)
        os.rmdir(intent.slot, dir_fd=private_fd)
        os.fsync(private_fd)

    def _verify_dir(
        self, parent_fd: int, name: str, members: tuple[Member, ...], *, dev: int
    ) -> int:
        """Exact flat manifest of single-link regular files; returns the dir inode."""
        try:
            fd, st = self._fs.open_dir_nofollow(parent_fd, name, expected_dev=dev)
        except FileNotFoundError, NotADirectoryError:
            raise _Conflict from None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EXDEV):  # symlink, other device
                raise _Conflict from None
            raise
        try:
            if self._fs.list_dir(fd) != sorted(m.name for m in members):
                raise _Conflict
            for m in members:
                if not _same_file(self._fs.lstat_entry(fd, m.name), m):
                    raise _Conflict
                self._verify_file(fd, m)
            return st.st_ino
        finally:
            os.close(fd)

    def _verify_file(self, dir_fd: int, m: Member) -> None:
        ok, _reason = self._fs.verify_regular_file(
            dir_fd,
            m.name,
            expected_dev=m.dev,
            expected_ino=m.ino,
            expected_size=m.size,
            expected_mtime_ns=m.mtime_ns,
            expected_sha256=m.sha256,
        )
        if not ok:
            raise _Conflict

    # --- commits ----------------------------------------------------------------------

    def _commit_captured(self, intent: Intent) -> Intent:
        now = _iso(self._now())
        try:
            with storage._tx(self._db, write=True) as db:
                cur = db.execute(
                    "UPDATE media_removals SET phase = 'captured', updated_at = ?"
                    " WHERE candidate_id = ? AND slot = ? AND phase = 'claimed'"
                    " AND conflict = 0",
                    (now, intent.candidate_id, intent.slot),
                )
                if cur.rowcount != 1:
                    raise _Retry
        except sqlite3.Error:
            # Unknown outcome: no unlink until a fresh read shows `captured`.
            raise _Retry from None
        return replace(intent, phase="captured")

    def _commit_removed(self, intent: Intent) -> None:
        now = _iso(self._now())
        try:
            with storage._tx(self._db, write=True) as db:
                if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                    raise _Retry
                held = db.execute(
                    "SELECT 1 FROM media_removals WHERE candidate_id = ? AND slot = ?"
                    " AND phase = 'captured' AND conflict = 0",
                    (intent.candidate_id, intent.slot),
                ).fetchone()
                cand = db.execute(
                    "SELECT version FROM candidates WHERE id = ?",
                    (intent.candidate_id,),
                ).fetchone()
                if held is None or cand is None:
                    raise _Retry
                if cand["version"] != intent.confirmed_version:
                    raise _Conflict
                # The import goes first (cascades C3 deliveries and the link cache);
                # the candidate cascades its files and plan.
                db.execute(
                    "DELETE FROM imports WHERE candidate_id = ?", (intent.candidate_id,)
                )
                db.execute(
                    "DELETE FROM candidates WHERE id = ?", (intent.candidate_id,)
                )
                db.execute(
                    "DELETE FROM media_removals WHERE candidate_id = ?",
                    (intent.candidate_id,),
                )
                if intent.published:
                    mark_library_dirty(db, now)
        except sqlite3.Error:
            if not self._settled(intent.candidate_id):
                raise _Retry from None

    def _settled(self, candidate_id: str) -> bool:
        try:
            with storage._tx(self._db) as db:
                return (
                    db.execute(
                        "SELECT 1 FROM media_removals WHERE candidate_id = ?"
                        " UNION ALL SELECT 1 FROM candidates WHERE id = ?",
                        (candidate_id, candidate_id),
                    ).fetchone()
                    is None
                )
        except sqlite3.Error:
            return False

    def _mark_conflict(self, intent: Intent) -> None:
        try:
            with storage._tx(self._db, write=True) as db:
                db.execute(
                    "UPDATE media_removals SET conflict = 1, updated_at = ?"
                    " WHERE candidate_id = ? AND slot = ?",
                    (_iso(self._now()), intent.candidate_id, intent.slot),
                )
        except sqlite3.Error:
            logger.warning("media: removal_conflict_unrecorded")
        logger.warning("media: removal_conflict phase=%s", intent.phase)


# --- post-delete library refresh ---------------------------------------------------


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    sent: bool = False
    generation: int | None = None
    error: str | None = None


def refresh_dirty_library(
    cfg: MediaConfig,
    client: JellyfinClient,
    *,
    mount_guard_factory: MountGuardFactory = MountGuard,
    database: Path | None = None,
    now: datetime | None = None,
    random_fn: RandomFn | None = None,
) -> RefreshOutcome:
    """Send one low-level Jellyfin refresh for a due dirty generation (no lock held).

    Success clears `pending` only for the generation it read; a newer delete during
    the send keeps it pending. Failure schedules a bounded retry for that generation.
    No import, delivery or timeline work is created.
    """
    now_dt = datetime.now(UTC) if now is None else now
    now_iso = _iso(now_dt)
    with storage._tx(database) as db:
        row = db.execute(
            "SELECT generation, attempts FROM library_dirty"
            " WHERE id = 1 AND pending = 1 AND due_at <= ?",
            (now_iso,),
        ).fetchone()
    if row is None:
        return RefreshOutcome()
    generation, attempts = row["generation"], row["attempts"]
    error: str | None = None
    result, mount = mount_guard_factory(cfg).open_verified()
    if mount is not None:
        mount.close()
    if not result.ok:
        error = "destination_mount_unavailable"  # never scan an empty mount point
    else:
        try:
            refreshed = client.refresh_library(cfg)
            if not refreshed.ok:
                error = refreshed.reason or "jellyfin_http_error"
        except Exception as exc:  # noqa: BLE001 - never leak raw exception text
            logger.warning(
                "media: library_refresh_error error_type=%s", type(exc).__name__
            )
            error = "delivery_error"
    with storage._tx(database, write=True) as db:
        if error is None:
            db.execute(
                "UPDATE library_dirty SET pending = 0, attempts = 0, last_error = NULL"
                " WHERE id = 1 AND generation = ?",
                (generation,),
            )
        else:
            db.execute(
                "UPDATE library_dirty SET attempts = ?, due_at = ?, last_error = ?"
                " WHERE id = 1 AND generation = ? AND pending = 1",
                (
                    attempts + 1,
                    compute_next_attempt_at(
                        now_dt, next_attempts=attempts + 1, random_fn=random_fn
                    ),
                    error[:64],
                    generation,
                ),
            )
    return RefreshOutcome(sent=error is None, generation=generation, error=error)
