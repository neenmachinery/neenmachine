"""Browser upload journal: counted chunks into private staging, then one verified handoff.

```text
creating ── exclusive create + sync parent + record identity ──→ receiving
receiving ── pwrite + fsync + CAS offset commit ───────────────→ receiving
receiving (offset = size) ── commit intent ──→ finalizing ──→ complete + observing candidate
cancel / expiry ── fstat open stage ──→ tombstone (dev, ino, size, mtime) replaces the row
tombstone ── fstatat same state → unlinkat → open file has no name left ──→ ended
```

A tombstoned partial is never a drop wherever it moves; only a positive event ends the
tombstone (our verified unlink, or a scan seeing that inode with another size or mtime
than every recorded one). A tombstone that knows only the inode (a hold the offline
restore carried forward) matches every state of it and is never superseded.

Ownership: `UploadAuthority` is the one owner of every journal decision. Each intent
(`create`, `chunk`, `seal`, `handoff`, `cancel`) and the reconcile pass take their locks
(order reconcile → owner), read the row fresh inside them, decide, act and commit
before releasing. At most one session is admitted and at most one body is received at
a time. Nothing here holds a lock or a transaction while waiting for network bytes; the
async handlers call these blocking steps through worker threads.

The private slot directory is `.staging/.web-uploads/` (owner-only). A slot name is
derived from the never-reused upload id. Required directory syncs fail closed.
"""

from __future__ import annotations

import errno
import logging
import os
import sqlite3
import stat
import threading
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from . import storage
from .config import MediaConfig
from .discovery import (
    Holds,
    IncomingScanResult,
    ObservedFile,
    classify_filename,
    scan_incoming,
)
from .fs import PosixMediaFilesystem
from .model import CandidateFileInput, MediaError, validate_hex32_id
from .mount import MountGuard, VerifiedMount
from .removals import removal_identities

logger = logging.getLogger("nm_core.media")

PRIVATE_DIR = ".web-uploads"
MAX_CHUNK_BYTES = 8 * 1024 * 1024
WRITE_SLICE_BYTES = 1024 * 1024
METADATA_ALLOWANCE_BYTES = 4 * 1024 * 1024
MAX_UPLOAD_BYTES = 1 << 50
MAX_NAME_BYTES = 255
IDLE_EXPIRY = timedelta(hours=24)
COMPLETE_KEEP = timedelta(hours=1)

_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
_O_STAGE = os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_O_PEEK = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

UPLOAD_OWNER = threading.Lock()
"""Process-wide upload owner: the single admitted session, its body, and its files."""

MountGuardFactory = Callable[[MediaConfig], MountGuard]


class UploadError(MediaError):
    """Fixed-copy upload refusal; `offset` is the authoritative committed offset."""

    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        *,
        offset: int | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(code, detail, status=status)
        self.offset = offset
        self.retry_after = retry_after


def _busy() -> UploadError:
    return UploadError(
        409, "upload_busy", "Another upload step is running. Try again.", retry_after=1
    )


def _unavailable() -> UploadError:
    return UploadError(503, "media_unavailable", "Media storage is not available.")


def _no_room() -> UploadError:
    return UploadError(507, "space_reserve", "Not enough room to add this file.")


def _integrity() -> UploadError:
    return UploadError(
        409, "upload_integrity", "The partial upload changed on disk and was kept."
    )


def _not_found() -> UploadError:
    return UploadError(404, "upload_not_found", "This upload is no longer available.")


@dataclass(frozen=True, slots=True)
class UploadRow:
    id: str
    client_id: str
    phase: str
    name: str | None
    size: int | None
    committed: int | None
    slot: str
    volume_dev: int
    parent_ino: int
    stage_ino: int | None
    target_leaf: str | None
    target_mtime_ns: int | None
    candidate_id: str | None
    error: str | None
    updated_at: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class UploadView:
    """Canonical session payload; `offset` is committed bytes only."""

    id: str
    state: str
    size: int | None
    offset: int | None
    expires_at: str
    candidate_id: str | None
    issue: str | None


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _row(r: sqlite3.Row) -> UploadRow:
    return UploadRow(**{k: r[k] for k in UploadRow.__slots__})


def view_of(row: UploadRow) -> UploadView:
    state = "receiving" if row.phase == "creating" else row.phase
    return UploadView(
        id=row.id,
        state=state,
        size=row.size if row.phase != "complete" else None,
        offset=row.committed if row.phase != "complete" else None,
        expires_at=row.expires_at,
        candidate_id=row.candidate_id,
        issue=row.error,
    )


def _strict_sync(fd: int) -> None:
    """fsync that never treats an unsupported or failed sync as success."""
    os.fsync(fd)


def validate_upload_name(raw: object) -> str:
    """Accept one safe leaf with a supported video extension (no subtitles, no paths)."""
    if not isinstance(raw, str):
        raise UploadError(422, "invalid_name", "This file name can't be used.")
    name = raw
    # Invalid code points (lone surrogates, unassigned) are refused before any encoding.
    if any(unicodedata.category(ch) in ("Cs", "Cn") for ch in name):
        raise UploadError(422, "invalid_name", "This file name can't be used.")
    if (
        not name
        or "/" in name
        or "\\" in name
        or name != name.strip()
        or name.startswith(".")
        or name != unicodedata.normalize("NFC", name)
        or len(name.encode("utf-8", errors="strict")) > MAX_NAME_BYTES
        or any(
            ord(ch) < 32
            or ord(ch) == 127
            or unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn")
            for ch in name
        )
    ):
        raise UploadError(422, "invalid_name", "This file name can't be used.")
    classified = classify_filename(name)
    if classified is None or classified[0] != "video":
        raise UploadError(
            415,
            "unsupported_type",
            "Only video files (mkv, mp4, m4v, avi, mov) can be added.",
        )
    return name


def validate_upload_size(raw: object) -> int:
    if type(raw) is not int or raw <= 0 or raw > MAX_UPLOAD_BYTES:
        raise UploadError(422, "invalid_size", "This file size can't be used.")
    return raw


def validate_client_id(raw: object) -> str:
    if not isinstance(raw, str) or len(raw) != 36:
        raise UploadError(400, "invalid_client_id", "Bad request.")
    try:
        parsed = uuid.UUID(raw)
    except ValueError:
        raise UploadError(400, "invalid_client_id", "Bad request.") from None
    if str(parsed) != raw:
        raise UploadError(400, "invalid_client_id", "Bad request.")
    return raw


def validate_upload_id(raw: str) -> str:
    try:
        return validate_hex32_id(raw)
    except MediaError:
        raise _not_found() from None


def _leaf_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


# --- journal -----------------------------------------------------------------


def _load(db: sqlite3.Connection, upload_id: str) -> UploadRow | None:
    r = db.execute("SELECT * FROM web_uploads WHERE id = ?", (upload_id,)).fetchone()
    return None if r is None else _row(r)


def read_upload(upload_id: str, *, database: Path | None) -> UploadRow | None:
    with storage._tx(database) as db:
        return _load(db, upload_id)


def _read_by_client(client_id: str, *, database: Path | None) -> UploadRow | None:
    with storage._tx(database) as db:
        r = db.execute(
            "SELECT * FROM web_uploads WHERE client_id = ?", (client_id,)
        ).fetchone()
    return None if r is None else _row(r)


def read_holds(*, database: Path | None) -> Holds:
    """Files owned by unresolved upload intents and the recorded states of aborted or
    carried-forward upload files, read in one transaction (raises on an unreadable DB)."""
    with storage._tx(database) as db:
        rows = db.execute(
            "SELECT volume_dev, stage_ino FROM web_uploads "
            "WHERE phase != 'complete' AND stage_ino IS NOT NULL"
        ).fetchall()
        tombs = db.execute(
            "SELECT volume_dev, ino, size, mtime_ns FROM upload_tombstones"
        ).fetchall()
    return Holds(
        identities=frozenset((r["volume_dev"], r["stage_ino"]) for r in rows),
        tombstones=frozenset(tuple(t) for t in tombs),
    )


@dataclass(frozen=True, slots=True)
class _Tombstone:
    volume_dev: int
    ino: int
    size: int | None
    mtime_ns: int | None
    parent_ino: int | None
    slot: str | None

    @property
    def identity(self) -> tuple[int, int, int | None, int | None]:
        return (self.volume_dev, self.ino, self.size, self.mtime_ns)

    def matches(self, st: os.stat_result) -> bool:
        """This file is the tombstoned one: same inode, and same recorded state if any."""
        return (st.st_dev, st.st_ino) == (self.volume_dev, self.ino) and (
            self.size is None
            or (st.st_size, st.st_mtime_ns) == (self.size, self.mtime_ns)
        )


_DELETE_TOMBSTONE = (
    "DELETE FROM upload_tombstones WHERE volume_dev = ? AND ino = ?"
    " AND size IS ? AND mtime_ns IS ?"
)


def _update(
    database: Path | None, upload_id: str, expect_phase: str, **fields: object
) -> None:
    cols = ", ".join(f"{k} = ?" for k in fields)
    with storage._tx(database, write=True) as db:
        cur = db.execute(
            f"UPDATE web_uploads SET {cols} WHERE id = ? AND phase = ?",
            (*fields.values(), upload_id, expect_phase),
        )
        if cur.rowcount != 1:
            raise _busy()


def _delete_row(database: Path | None, upload_id: str) -> None:
    with storage._tx(database, write=True) as db:
        db.execute("DELETE FROM web_uploads WHERE id = ?", (upload_id,))


# --- filesystem ----------------------------------------------------------------


@dataclass(slots=True)
class _Place:
    mount: VerifiedMount
    private_fd: int

    def close(self) -> None:
        try:
            os.close(self.private_fd)
        except OSError:
            pass
        self.mount.close()


def _open_place(
    cfg: MediaConfig, guard_factory: MountGuardFactory, *, create: bool = False
) -> _Place:
    """Open the verified volume and the private upload directory (no-follow, same device)."""
    result, mount = guard_factory(cfg).open_verified()
    if not result.ok or mount is None:
        raise _unavailable()
    staging_fd = mount.child_fds[".staging"]
    try:
        try:
            fd = os.open(PRIVATE_DIR, _O_DIR, dir_fd=staging_fd)
        except FileNotFoundError:
            if not create:
                raise
            os.mkdir(PRIVATE_DIR, 0o700, dir_fd=staging_fd)
            _strict_sync(staging_fd)
            fd = os.open(PRIVATE_DIR, _O_DIR, dir_fd=staging_fd)
        st = os.fstat(fd)
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_dev != mount.root_dev
            or stat.S_IMODE(st.st_mode) != 0o700
        ):
            os.close(fd)
            raise _integrity()
    except UploadError:
        mount.close()
        raise
    except OSError:
        mount.close()
        raise _unavailable() from None
    return _Place(mount=mount, private_fd=fd)


def _check_place(place: _Place, row: UploadRow) -> None:
    st = os.fstat(place.private_fd)
    if (st.st_dev, st.st_ino) != (row.volume_dev, row.parent_ino):
        raise _integrity()


def _lstat(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None


def _open_stage(place: _Place, row: UploadRow) -> int:
    """Open the recorded stage file and verify identity, type, links, and mode."""
    try:
        fd = os.open(row.slot, _O_STAGE, dir_fd=place.private_fd)
    except OSError:
        raise _integrity() from None
    st = os.fstat(fd)
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_nlink != 1
        or (st.st_dev, st.st_ino) != (row.volume_dev, row.stage_ino)
        or stat.S_IMODE(st.st_mode) != 0o600
    ):
        os.close(fd)
        raise _integrity()
    return fd


def _settle_tail(fd: int, committed: int) -> os.stat_result:
    """Make the file length equal the durable offset; a short file is an integrity error."""
    st = os.fstat(fd)
    if st.st_size < committed:
        raise _integrity()
    if st.st_size > committed:
        os.ftruncate(fd, committed)
        _strict_sync(fd)
        st = os.fstat(fd)
    return st


def _require_room(cfg: MediaConfig, free: int | None, *, unallocated: int) -> None:
    """available ≥ reserve + not-yet-allocated promised bytes + metadata allowance.

    `free` is a sample taken now from the pinned verified volume fd.
    """
    if cfg.reserve_bytes is None or free is None:
        raise _unavailable()
    if free < cfg.reserve_bytes + unallocated + METADATA_ALLOWANCE_BYTES:
        raise _no_room()


def _allocated_prefix(st: os.stat_result, committed: int, block: int) -> int:
    """Credit only allocation actually observed, clamped to the confirmed prefix."""
    allocated = min(st.st_blocks * 512, committed)
    return allocated - (allocated % block) if block > 0 else 0


def _block_size(fd: int) -> int:
    try:
        return max(int(os.fstatvfs(fd).f_frsize), 1)
    except OSError:
        return 4096


# --- the authority ------------------------------------------------------------------

Intent = Literal["create", "chunk", "seal", "handoff", "cancel", "cancel_client"]
"""Every upload journal decision is one of these, made by `UploadAuthority.mutate`."""

# Intents that can move bytes into or out of `incoming/`, or drop a hold, also take the
# reconcile lock (order: reconcile → owner). The rest touch only the private stage.
_TAKES_RECONCILE: dict[str, bool] = {
    "create": False,
    "chunk": False,
    "seal": False,
    "handoff": True,
    "cancel": True,
    "cancel_client": True,
}


class _Contended(UploadError):
    """A lock the intent needs is held by another step: nothing was read or changed.

    Distinct from the post-owner `409 upload_busy`, which is decided on the journal
    and proves the asked-for UUID is not admitted; this proves nothing about it.
    """

    def __init__(self) -> None:
        super().__init__(
            503,
            "upload_owner_busy",
            "Another upload step is running. Try again.",
            retry_after=1,
        )


class UploadAuthority:
    """The one owner of every upload journal decision.

    `mutate(intent, key)` takes the intent's locks (reconcile → owner, non-blocking),
    reads the row fresh inside them, decides, acts, and commits before it releases.
    `chunk` hands that lifetime to the returned `ChunkWriter`, which releases it when it
    is closed. `reconcile_pass` (caller holds reconcile) runs recovery and expiry under
    the owner with the same per-row handlers, and `holds()` reads the hold view.

    Cancel and expiry never retire a hold by absence: the hold becomes a tombstone of
    the partial's exact state (`_retire`), which only a positive event ends. A
    `creating` intent that never recorded a file has nothing to keep. Any other
    absence or mismatch keeps the row, its hold, and the evidence.
    """

    def __init__(
        self,
        *,
        config_loader: Callable[[], MediaConfig],
        mount_guard_factory: MountGuardFactory,
        database: Path | None,
        owner: threading.Lock = UPLOAD_OWNER,
        reconcile: threading.Lock | None = None,
        now_fn: Callable[[], datetime] = _now,
    ) -> None:
        self._cfg = config_loader
        self._guards = mount_guard_factory
        self._db = database
        self.owner = owner
        if reconcile is None:
            from .reconciler import _RECONCILE_LOCK

            reconcile = _RECONCILE_LOCK
        self.reconcile = reconcile
        self._now = now_fn

    # Public entries -------------------------------------------------------------------

    def mutate(self, intent: Intent, key: str, **args: object):
        """Run one intent inside its lock lifetime on the row read inside it."""
        release: Callable[[], None] | None = self._acquire(intent)
        try:
            if intent == "create":
                return self._create(key, **args)
            if intent == "cancel_client":
                # Lookup is not admission: the row this client UUID made (if any) is
                # resolved here without finishing its slot first.
                return self._cancel(_read_by_client(key, database=self._db))
            row = read_upload(key, database=self._db)
            if intent == "chunk":
                writer = self._open_chunk(row, release, **args)
                release = None  # the writer owns the lifetime from here
                return writer
            if intent == "seal":
                return self._seal(row)
            if intent == "handoff":
                return self._handoff(row)
            return self._cancel(row)
        finally:
            if release is not None:
                release()

    def complete(self, upload_id: str) -> UploadRow:
        """Seal under the owner, then hand off under reconcile → owner when both are free.

        When the reconcile lock is busy the sealed intent stays durable and the next
        reconcile pass settles it first.
        """
        row = self.mutate("seal", upload_id)
        if row.phase != "finalizing":
            return row
        try:
            return self.mutate("handoff", upload_id)
        except _Contended:
            return row

    def holds(self) -> Holds | None:
        """The hold view read fresh now; None when a journal cannot be read.

        It holds the files of unresolved upload intents, the exact states of aborted
        partials, and the files of unresolved removals.

        Callers hold the reconcile lock: holds that cover `incoming/` change only under it.
        """
        try:
            holds = read_holds(database=self._db)
            return Holds(
                identities=holds.identities | removal_identities(database=self._db),
                tombstones=holds.tombstones,
            )
        except sqlite3.Error:
            logger.warning("media: upload_journal_unreadable")
            return None

    def reconcile_pass(self) -> Holds | None:
        """Reconcile lock held: recovery and expiry under the owner, then the hold view.

        Rows are loaded only after the owner is taken. A busy owner skips recovery this
        pass and only reads the holds. None means the journal cannot be read: the
        caller mutates nothing in held scope this pass.
        """
        if self.owner.acquire(blocking=False):
            try:
                try:
                    rows = self._load_all()
                    tombs = self._load_tombstones()
                except sqlite3.Error:
                    logger.warning("media: upload_journal_unreadable")
                    return None
                self._recover_rows(rows, tombs)
            finally:
                self.owner.release()
        return self.holds()

    def observe_intake(self, scan: IncomingScanResult, holds: Holds) -> None:
        """Reconcile lock held, after a scan with the hold view `holds`; takes the owner.

        A tombstoned inode now holding a different file (size or mtime changed) ends
        exactly the states that observation supersedes: the positive event. Where each
        held or tombstoned file sits in `incoming/` now is recorded for display only;
        nothing is dropped because a file was not seen. A busy owner skips this pass.
        """
        if not self.owner.acquire(blocking=False):
            return
        try:
            with storage._tx(self._db, write=True) as db:
                for f in scan.reused:
                    for state in holds.superseded(f):
                        db.execute(_DELETE_TOMBSTONE, state)
                db.execute(
                    "UPDATE upload_tombstones SET seen_relpath = NULL"
                    " WHERE seen_relpath IS NOT NULL"
                )
                db.execute(
                    "UPDATE web_uploads SET seen_relpath = NULL"
                    " WHERE seen_relpath IS NOT NULL"
                )
                for f in scan.tombstoned:
                    db.execute(
                        "UPDATE upload_tombstones SET seen_relpath = ? WHERE"
                        " volume_dev = ? AND ino = ? AND (size IS NULL OR"
                        " (size = ? AND mtime_ns = ?))",
                        (f.relpath, f.source_dev, f.source_ino, f.size, f.mtime_ns),
                    )
                # A held file in intake other than its own handoff target: a partial
                # someone moved out of the private stage.
                for f in scan.held:
                    db.execute(
                        "UPDATE web_uploads SET seen_relpath = ? WHERE phase != 'complete'"
                        " AND volume_dev = ? AND stage_ino = ?"
                        " AND ? IS NOT 'incoming/' || target_leaf",
                        (f.relpath, f.source_dev, f.source_ino, f.relpath),
                    )
        except sqlite3.Error:
            logger.warning("media: upload_tombstones_unwritable")
        finally:
            self.owner.release()

    # Lifetime -------------------------------------------------------------------------

    def _acquire(self, intent: Intent) -> Callable[[], None]:
        locks = (
            (self.reconcile, self.owner) if _TAKES_RECONCILE[intent] else (self.owner,)
        )
        taken: list[threading.Lock] = []
        for lock in locks:
            if not lock.acquire(blocking=False):
                for held in reversed(taken):
                    held.release()
                raise _Contended()
            taken.append(lock)
        done = [False]

        def release() -> None:
            if done[0]:
                return
            done[0] = True
            for held in reversed(taken):
                held.release()

        return release

    # create ---------------------------------------------------------------------------

    def _create(
        self, client_id: str, *, name: str, size: int
    ) -> tuple[UploadView, bool]:
        """Admit one session (returns `(view, created)`); same UUID + inputs is a retry."""
        now = self._now()
        cfg = self._cfg()
        with storage._tx(self._db) as db:
            existing = db.execute(
                "SELECT * FROM web_uploads WHERE client_id = ?", (client_id,)
            ).fetchone()
            # One admitted session. Another one is never superseded before its durable
            # idle expiry, which only the reconcile pass carries out. A row kept only as
            # integrity evidence authorizes no writes and does not block admission.
            busy = db.execute(
                "SELECT 1 FROM web_uploads WHERE phase != 'complete'"
                " AND coalesce(error, '') != 'integrity' LIMIT 1"
            ).fetchone()
        if existing is not None:
            row = _row(existing)
            if row.phase != "complete" and (row.name, row.size) != (name, size):
                raise UploadError(409, "client_id_conflict", "Bad request.")
            if row.phase == "creating":
                row = self._finish_creating(cfg, row)
            return view_of(row), False
        if busy is not None:
            raise UploadError(
                409, "upload_busy", "Another file is still being added.", retry_after=5
            )
        place = _open_place(cfg, self._guards, create=True)
        try:
            _require_room(cfg, place.mount.sample_free(), unallocated=size)
            upload_id = storage.new_id()
            pst = os.fstat(place.private_fd)
            stamp = _iso(now)
            with storage._tx(self._db, write=True) as db:
                db.execute(
                    "INSERT INTO web_uploads (id, client_id, phase, name, size, committed,"
                    " slot, volume_dev, parent_ino, created_at, updated_at, expires_at)"
                    " VALUES (?, ?, 'creating', ?, ?, 0, ?, ?, ?, ?, ?, ?)",
                    (
                        upload_id,
                        client_id,
                        name,
                        size,
                        f"{upload_id}.part",
                        pst.st_dev,
                        pst.st_ino,
                        stamp,
                        stamp,
                        _iso(now + IDLE_EXPIRY),
                    ),
                )
            row = read_upload(upload_id, database=self._db)
            assert row is not None
            row = self._create_slot(place, row)
        finally:
            place.close()
        logger.info("media: upload_admitted")
        return view_of(row), True

    def _create_slot(self, place: _Place, row: UploadRow) -> UploadRow:
        """Exclusive create of the journaled slot, sync, then record identity."""
        _check_place(place, row)
        try:
            fd = os.open(
                row.slot,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=place.private_fd,
            )
        except FileExistsError:
            fd = self._adopt_created_slot(place, row)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise _no_room() from None
            raise _unavailable() from None
        try:
            os.fchmod(fd, 0o600)
            _strict_sync(fd)
            st = os.fstat(fd)
        finally:
            os.close(fd)
        _strict_sync(place.private_fd)
        _update(
            self._db,
            row.id,
            "creating",
            phase="receiving",
            stage_ino=st.st_ino,
            updated_at=_iso(self._now()),
        )
        loaded = read_upload(row.id, database=self._db)
        assert loaded is not None
        return loaded

    def _adopt_created_slot(self, place: _Place, row: UploadRow) -> int:
        """A `creating` intent may claim only the empty owner-only single-link file it made."""
        fd = os.open(
            row.slot,
            os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=place.private_fd,
        )
        st = os.fstat(fd)
        if not _is_unrecorded_slot(st, row):
            os.close(fd)
            raise _integrity()
        return fd

    def _finish_creating(self, cfg: MediaConfig, row: UploadRow) -> UploadRow:
        place = _open_place(cfg, self._guards)
        try:
            return self._create_slot(place, row)
        finally:
            place.close()

    # chunk ----------------------------------------------------------------------------

    def _open_chunk(
        self,
        row: UploadRow | None,
        release: Callable[[], None],
        *,
        offset: int,
        length: int,
    ) -> ChunkWriter:
        """Pre-receive checks: mount, row, offset, range, identity, tail, and room."""
        cfg = self._cfg()
        if row is None:
            raise _not_found()
        if row.phase == "complete":
            raise UploadError(409, "already_complete", "This upload already finished.")
        if row.phase != "receiving":
            raise UploadError(
                409,
                "upload_not_receiving",
                "This upload is not accepting data.",
                offset=row.committed,
            )
        assert row.size is not None and row.committed is not None
        if offset != row.committed:
            raise UploadError(
                409, "offset_mismatch", "Upload position changed.", offset=row.committed
            )
        if offset + length > row.size:
            raise UploadError(400, "invalid_range", "Chunk is outside the file.")
        place = _open_place(cfg, self._guards)
        fd = -1
        try:
            _check_place(place, row)
            fd = _open_stage(place, row)
            _settle_tail(fd, row.committed)
            writer = ChunkWriter(self, cfg, row, place, fd, offset, length, release)
            writer.require_room()  # refuse before any body byte is received
        except BaseException:
            if fd >= 0:
                os.close(fd)
            place.close()
            raise
        return writer

    # seal and handoff -------------------------------------------------------------------

    def _seal(self, row: UploadRow | None) -> UploadRow:
        """Verified full stage → durable `finalizing` intent with the expected tuple."""
        if row is None:
            raise _not_found()
        if row.phase in ("finalizing", "complete"):
            return row
        if row.phase != "receiving":
            raise _busy()
        assert row.size is not None and row.committed is not None
        if row.committed != row.size:
            raise UploadError(
                409,
                "incomplete_upload",
                "The file is not fully sent yet.",
                offset=row.committed,
            )
        place = _open_place(self._cfg(), self._guards)
        try:
            _check_place(place, row)
            fd = _open_stage(place, row)
            try:
                st = _settle_tail(fd, row.committed)
                _strict_sync(fd)
            finally:
                os.close(fd)
        finally:
            place.close()
        _update(
            self._db,
            row.id,
            "receiving",
            phase="finalizing",
            target_leaf=row.name,
            target_mtime_ns=st.st_mtime_ns,
            error=None,
            updated_at=_iso(self._now()),
        )
        loaded = read_upload(row.id, database=self._db)
        assert loaded is not None
        return loaded

    def _handoff(self, row: UploadRow | None) -> UploadRow:
        if row is None:
            raise _not_found()
        if row.phase != "finalizing":
            return row
        result, mount = self._guards(self._cfg()).open_verified()
        if not result.ok or mount is None:
            raise _unavailable()
        with mount:
            return self._settle_handoff(row, mount)

    def _settle_handoff(self, row: UploadRow, mount: VerifiedMount) -> UploadRow:
        """Rename the stage into incoming/ (no replace) and register; keep the intent on
        any transient failure (the next pass retries from the durable observation)."""
        try:
            return self._rename_and_register(row, mount)
        except (OSError, sqlite3.Error) as exc:
            logger.warning(
                "media: upload_handoff_retry error_type=%s", type(exc).__name__
            )
            try:
                return self._record_issue(row, "busy")
            except sqlite3.Error:
                raise _unavailable() from None

    def _rename_and_register(self, row: UploadRow, mount: VerifiedMount) -> UploadRow:
        """Decision table on the durable finalizing observation:

        expected stage + incoming absent  → floor check, exclusive rename, register;
        expected stage + incoming present → name conflict (stage kept, abort allowed);
        stage absent + exact incoming     → re-sync parents and register;
        anything else                     → integrity conflict, nothing published.
        """
        cfg = self._cfg()
        assert row.target_leaf is not None and row.size is not None
        incoming_fd = mount.child_fds["incoming"]
        try:
            private_fd = os.open(
                PRIVATE_DIR, _O_DIR, dir_fd=mount.child_fds[".staging"]
            )
        except OSError:
            return self._record_issue(row, "integrity")
        try:
            pst = os.fstat(private_fd)
            if (pst.st_dev, pst.st_ino) != (row.volume_dev, row.parent_ino):
                return self._record_issue(row, "integrity")
            expected = (row.volume_dev, row.stage_ino, row.size, row.target_mtime_ns)
            stage = _lstat(private_fd, row.slot)
            target = _lstat(incoming_fd, row.target_leaf)

            def exact(st: os.stat_result | None) -> bool:
                return (
                    st is not None
                    and stat.S_ISREG(st.st_mode)
                    and st.st_nlink == 1
                    and (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) == expected
                )

            if exact(stage) and target is None:
                if any(
                    _leaf_key(n) == _leaf_key(row.target_leaf)
                    for n in os.listdir(incoming_fd)
                ):
                    return self._record_issue(row, "name_conflict")
                try:
                    _require_room(cfg, mount.sample_free(), unallocated=0)
                except UploadError as exc:
                    return self._record_issue(row, exc.code)
                try:
                    PosixMediaFilesystem().rename_exclusive(
                        private_fd, row.slot, incoming_fd, row.target_leaf
                    )
                except FileExistsError:
                    return self._record_issue(row, "name_conflict")
                except OSError as exc:
                    if exc.errno == errno.ENOSPC:
                        return self._record_issue(row, "space_reserve")
                    raise
                _strict_sync(incoming_fd)
                _strict_sync(private_fd)
                if not exact(_lstat(incoming_fd, row.target_leaf)):
                    return self._record_issue(row, "integrity")
            elif exact(stage) and target is not None:
                return self._record_issue(row, "name_conflict")
            elif stage is None and exact(target):
                _strict_sync(incoming_fd)
                _strict_sync(private_fd)
            else:
                return self._record_issue(row, "integrity")
        finally:
            os.close(private_fd)
        return self._register(row, mount)

    def _register(self, row: UploadRow, mount: VerifiedMount) -> UploadRow:
        """One transaction: insert the exact group whose video is our inode, mark complete.

        The group is the normal grouping of the fresh scan. When another active owner
        holds a member (a companion subtitle, say), nothing is registered: the intent
        stays `finalizing` with its hold, and a later pass retries once that owner has
        moved on. The group is never narrowed to the video alone.
        """
        own = (row.volume_dev, row.stage_ino)
        current = read_holds(database=self._db)
        scan = scan_incoming(
            mount,
            holds=Holds(
                identities=current.identities - {own}, tombstones=current.tombstones
            ),
        )
        group = next(
            (
                g
                for g in scan.groups
                if g.group_kind == "movie"
                and (g.primary.source_dev, g.primary.source_ino) == own
            ),
            None,
        )
        if group is None:
            return self._record_issue(row, "busy")
        # The scan is a fresh read: the inode it found must still be the durable target
        # (same leaf, size, and mtime), else an edit or rename happened since the check.
        primary = group.primary
        if primary.relpath != f"incoming/{row.target_leaf}" or (
            primary.source_dev,
            primary.source_ino,
            primary.size,
            primary.mtime_ns,
        ) != (row.volume_dev, row.stage_ino, row.size, row.target_mtime_ns):
            return self._record_issue(row, "integrity")
        now = _iso(self._now())
        try:
            with storage._tx(self._db, write=True) as db:
                current = _load(db, row.id)
                if current is None or current.phase != "finalizing":
                    raise _busy()
                if _identity_owned(db, group.members):
                    raise sqlite3.IntegrityError("member owned")
                candidate_id = storage.insert_observing_group(
                    db,
                    source_relpath=group.primary.relpath,
                    files=_observing_inputs(group.members),
                    now=now,
                )
                db.execute(
                    "UPDATE web_uploads SET phase = 'complete', candidate_id = ?,"
                    " name = NULL, size = NULL, committed = NULL, error = NULL,"
                    " updated_at = ?, expires_at = ? WHERE id = ?",
                    (candidate_id, now, _iso(self._now() + COMPLETE_KEEP), row.id),
                )
        except sqlite3.IntegrityError:
            return self._record_issue(row, "busy")
        logger.info("media: upload_handoff_complete")
        loaded = read_upload(row.id, database=self._db)
        assert loaded is not None
        return loaded

    def _record_issue(self, row: UploadRow, issue: str) -> UploadRow:
        """Keep the row (and its hold); remember why it cannot move on."""
        if row.error != issue:
            logger.warning("media: upload_blocked phase=%s reason=%s", row.phase, issue)
            with storage._tx(self._db, write=True) as db:
                db.execute(
                    "UPDATE web_uploads SET error = ? WHERE id = ? AND phase = ?",
                    (issue, row.id, row.phase),
                )
        loaded = read_upload(row.id, database=self._db)
        assert loaded is not None
        return loaded

    # cancel, expiry and cleanup -------------------------------------------------------------

    def _cancel(self, row: UploadRow | None) -> None:
        """Verified abort. A handoff already in incoming/ finishes instead of aborting."""
        if row is None:
            return  # already absent: a cleanup committed earlier
        if row.phase == "complete":
            raise UploadError(409, "already_complete", "This upload already finished.")
        place = _open_place(self._cfg(), self._guards, create=True)
        try:
            _check_place(place, row)
            if row.phase == "finalizing" and _lstat(place.private_fd, row.slot) is None:
                settled = self._settle_handoff(row, place.mount)
                if settled.phase == "complete":
                    raise UploadError(
                        409, "already_complete", "This upload already finished."
                    )
                raise _integrity() if settled.error == "integrity" else _busy()
            self._retire(place, row)
        finally:
            place.close()

    def _retire(self, place: _Place, row: UploadRow) -> None:
        """Cancel and expiry: the row's hold becomes a tombstone of the partial's exact
        state, then the partial is unlinked only if its name still has that state.

        The state comes from fstat on the opened stage before any unlink; the row
        delete and the tombstone insert are one transaction, so the partial is never
        unexcluded. A name that is missing or points elsewhere at the unlink changes
        nothing more: the tombstone still excludes the partial wherever it went.
        """
        st = _lstat(place.private_fd, row.slot)
        if st is None:
            if row.phase == "creating" and row.stage_ino is None:
                _delete_row(self._db, row.id)  # never recorded a file
                logger.info("media: upload_aborted")
                return
            self._record_issue(row, "integrity")
            raise _integrity()
        if not _is_own_slot(st, row):
            self._record_issue(row, "integrity")
            raise _integrity()
        try:
            fd = os.open(row.slot, _O_PEEK, dir_fd=place.private_fd)
        except FileNotFoundError:
            self._record_issue(row, "integrity")
            raise _integrity() from None
        except OSError:
            raise _unavailable() from None
        try:
            fst = os.fstat(fd)
            if not _is_own_slot(fst, row) or fst.st_ino != st.st_ino:
                self._record_issue(row, "integrity")
                raise _integrity()
            tomb = _Tombstone(
                volume_dev=fst.st_dev,
                ino=fst.st_ino,
                size=fst.st_size,
                mtime_ns=fst.st_mtime_ns,
                parent_ino=row.parent_ino,
                slot=row.slot,
            )
            with storage._tx(self._db, write=True) as db:
                cur = db.execute(
                    "DELETE FROM web_uploads WHERE id = ? AND phase = ?",
                    (row.id, row.phase),
                )
                if cur.rowcount != 1:
                    raise _busy()
                db.execute(
                    "INSERT OR IGNORE INTO upload_tombstones (volume_dev, ino, size,"
                    " mtime_ns, parent_ino, slot, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (*tomb.identity, tomb.parent_ino, tomb.slot, _iso(self._now())),
                )
            logger.info("media: upload_aborted")
            self._unlink_tombstoned(place.private_fd, tomb, fd)
        finally:
            os.close(fd)

    def _unlink_tombstoned(self, private_fd: int, tomb: _Tombstone, fd: int) -> None:
        """Unlink the slot by name only when its fstatat state is the tombstone's, and
        end the tombstone only when the open file then has no name left anywhere."""
        try:
            assert tomb.slot is not None
            cur = _lstat(private_fd, tomb.slot)
            if cur is None or not stat.S_ISREG(cur.st_mode) or not tomb.matches(cur):
                return
            os.unlink(tomb.slot, dir_fd=private_fd)
            _strict_sync(private_fd)
            if os.fstat(fd).st_nlink != 0:
                return  # another name still reaches the partial
        except OSError as exc:
            logger.warning(
                "media: upload_unlink_kept error_type=%s", type(exc).__name__
            )
            return
        try:
            with storage._tx(self._db, write=True) as db:
                db.execute(_DELETE_TOMBSTONE, tomb.identity)
        except sqlite3.Error:
            logger.warning("media: upload_tombstones_unwritable")

    def _replay_tombstone(self, place: _Place, tomb: _Tombstone) -> None:
        """Retry the unlink of a tombstoned partial still at its own slot name."""
        if tomb.slot is None or os.fstat(place.private_fd).st_ino != tomb.parent_ino:
            return
        try:
            fd = os.open(tomb.slot, _O_PEEK, dir_fd=place.private_fd)
        except OSError:
            return  # gone or elsewhere: the tombstone keeps excluding it
        try:
            if tomb.matches(os.fstat(fd)):
                self._unlink_tombstoned(place.private_fd, tomb, fd)
        finally:
            os.close(fd)

    # recovery ----------------------------------------------------------------------------

    def _load_all(self) -> list[UploadRow]:
        with storage._tx(self._db) as db:
            return [_row(r) for r in db.execute("SELECT * FROM web_uploads").fetchall()]

    def _load_tombstones(self) -> list[_Tombstone]:
        with storage._tx(self._db) as db:
            rows = db.execute(
                "SELECT volume_dev, ino, size, mtime_ns, parent_ino, slot"
                " FROM upload_tombstones"
            ).fetchall()
        return [_Tombstone(*r) for r in rows]

    def _recover_rows(self, rows: list[UploadRow], tombs: list[_Tombstone]) -> None:
        now = self._now()
        expired_complete = [
            r.id
            for r in rows
            if r.phase == "complete" and _parse_iso(r.expires_at) <= now
        ]
        if expired_complete:
            with storage._tx(self._db, write=True) as db:
                db.executemany(
                    "DELETE FROM web_uploads WHERE id = ? AND phase = 'complete'",
                    [(i,) for i in expired_complete],
                )
        pending = [r for r in rows if r.phase != "complete"]
        if not pending and not tombs:
            return
        try:
            place = _open_place(self._cfg(), self._guards, create=True)
        except UploadError:
            return
        try:
            for row in pending:
                try:
                    self._recover_row(place, row, now)
                except (UploadError, OSError, sqlite3.Error) as exc:
                    logger.warning(
                        "media: upload_recovery_skipped phase=%s error_type=%s",
                        row.phase,
                        type(exc).__name__,
                    )
            for tomb in tombs:
                try:
                    self._replay_tombstone(place, tomb)
                except OSError as exc:
                    logger.warning(
                        "media: upload_tombstone_replay_skipped error_type=%s",
                        type(exc).__name__,
                    )
        finally:
            place.close()

    def _recover_row(self, place: _Place, row: UploadRow, now: datetime) -> None:
        _check_place(place, row)
        expired = _parse_iso(row.expires_at) <= now
        if row.phase == "creating":
            if expired:
                self._retire(place, row)
            else:
                self._create_slot(place, row)
        elif row.phase == "receiving":
            if expired:
                self._retire(place, row)
                return
            assert row.committed is not None
            try:
                fd = _open_stage(place, row)
            except UploadError:
                self._record_issue(row, "integrity")
                raise
            try:
                _settle_tail(fd, row.committed)
            finally:
                os.close(fd)
        elif row.phase == "finalizing":
            if (
                expired
                and row.error in ("name_conflict", "space_reserve")
                and _lstat(place.private_fd, row.slot) is not None
            ):
                self._retire(place, row)
                return
            self._settle_handoff(row, place.mount)


def _is_unrecorded_slot(st: os.stat_result, row: UploadRow) -> bool:
    """The empty owner-only file a `creating` intent made before it recorded identity."""
    return (
        stat.S_ISREG(st.st_mode)
        and st.st_nlink == 1
        and st.st_size == 0
        and st.st_dev == row.volume_dev
        and stat.S_IMODE(st.st_mode) == 0o600
    )


def _is_own_slot(st: os.stat_result, row: UploadRow) -> bool:
    if row.stage_ino is None:
        return _is_unrecorded_slot(st, row)
    return (
        stat.S_ISREG(st.st_mode)
        and st.st_nlink == 1
        and (st.st_dev, st.st_ino) == (row.volume_dev, row.stage_ino)
    )


def _identity_owned(db: sqlite3.Connection, members: tuple[ObservedFile, ...]) -> bool:
    for m in members:
        hit = db.execute(
            "SELECT 1 FROM candidate_files WHERE is_active = 1 AND "
            "(current_relpath = ? OR (source_dev = ? AND source_ino = ?)) LIMIT 1",
            (m.relpath, m.source_dev, m.source_ino),
        ).fetchone()
        if hit is not None:
            return True
    return False


def _observing_inputs(members: tuple[ObservedFile, ...]) -> list[CandidateFileInput]:
    return [
        CandidateFileInput(
            kind=m.kind,
            current_relpath=m.relpath,
            source_dev=m.source_dev,
            source_ino=m.source_ino,
            size=m.size,
            mtime_ns=m.mtime_ns,
        )
        for m in members
    ]


class ChunkWriter:
    """One counted chunk inside the authority's owner lifetime: bounded `pwrite`s, each
    after a fresh room check, then fsync + CAS commit. `close` settles the tail and ends
    the lifetime (releases the owner)."""

    def __init__(
        self,
        authority: UploadAuthority,
        cfg: MediaConfig,
        row: UploadRow,
        place: _Place,
        fd: int,
        offset: int,
        length: int,
        release: Callable[[], None],
    ) -> None:
        self._a = authority
        self._cfg = cfg
        self._row = row
        self._place = place
        self._fd = fd
        self._block = _block_size(fd)
        self._release = release
        self.offset = offset
        self.length = length
        self.written = 0
        self._closed = False

    def require_room(self) -> None:
        """Resample free blocks from the pinned volume fd; credit the allocated prefix."""
        assert self._row.size is not None
        try:
            st = os.fstat(self._fd)
        except OSError:
            raise _unavailable() from None
        allocated = _allocated_prefix(st, self.offset + self.written, self._block)
        _require_room(
            self._cfg,
            self._place.mount.sample_free(),
            unallocated=self._row.size - allocated,
        )

    def write(self, data: bytes | bytearray | memoryview) -> None:
        if self.written + len(data) > self.length:
            raise UploadError(400, "body_length_mismatch", "Chunk size did not match.")
        view = memoryview(data)
        while view:
            self.require_room()  # each actual write, short-write retries included
            try:
                n = os.pwrite(self._fd, view, self.offset + self.written)
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise _no_room() from None
                raise _unavailable() from None
            if n <= 0:
                raise _unavailable()
            self.written += n
            view = view[n:]

    def commit(self) -> UploadView:
        """Exact EOF: fsync then CAS old offset → new. The receipt is the row read in the
        same transaction (or, after an unknown outcome, re-read while still owned)."""
        if self.written != self.length:
            raise UploadError(400, "body_length_mismatch", "Chunk size did not match.")
        try:
            _strict_sync(self._fd)
        except OSError:
            raise _unavailable() from None
        new = self.offset + self.length
        now = self._a._now()
        try:
            with storage._tx(self._a._db, write=True) as db:
                cur = db.execute(
                    "UPDATE web_uploads SET committed = ?, updated_at = ?, expires_at = ?"
                    " WHERE id = ? AND phase = 'receiving' AND committed = ?",
                    (
                        new,
                        _iso(now),
                        _iso(now + IDLE_EXPIRY),
                        self._row.id,
                        self.offset,
                    ),
                )
                if cur.rowcount != 1:
                    raise _integrity()
                receipt = _load(db, self._row.id)
                assert receipt is not None
            return view_of(receipt)
        except sqlite3.Error:
            current = self._reread()
            if current is not None and current.committed == new:
                return view_of(current)
            raise

    def _reread(self) -> UploadRow | None:
        try:
            return read_upload(self._row.id, database=self._a._db)
        except sqlite3.Error:
            return None

    def close(self, *, committed: bool) -> None:
        """Settle, then end the lifetime: drop an uncommitted tail only when the old
        offset is known durable; an unknown outcome keeps the tail for the next chunk."""
        if self._closed:
            return
        self._closed = True
        try:
            if not committed:
                durable = self._reread()
                if durable is not None and durable.committed == self.offset:
                    os.ftruncate(self._fd, self.offset)
                    _strict_sync(self._fd)
        finally:
            try:
                os.close(self._fd)
                self._place.close()
            finally:
                self._release()
