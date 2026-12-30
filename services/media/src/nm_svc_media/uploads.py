"""Browser upload journal: counted chunks into private staging, then one verified handoff.

```text
creating ── exclusive create + sync parent + record identity ──→ receiving
receiving ── pwrite + fsync + CAS offset commit ───────────────→ receiving
receiving (offset = size) ── commit intent ──→ finalizing ──→ complete + observing candidate
```

Ownership: one process-wide owner lock covers every upload row and private file
mutation; at most one session is admitted and at most one body is received at a time.
Lock order is reconcile → owner. Nothing here holds a lock or a transaction while
waiting for network bytes; the async handlers in `app.py` call these blocking steps
through worker threads.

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

from . import storage
from .config import MediaConfig
from .discovery import (
    HeldIdentities,
    ObservedFile,
    classify_filename,
    scan_incoming,
)
from .fs import PosixMediaFilesystem
from .model import CandidateFileInput, MediaError, validate_hex32_id
from .mount import MountGuard, VerifiedMount

logger = logging.getLogger("nm_core.media")

PRIVATE_DIR = ".web-uploads"
MAX_CHUNK_BYTES = 8 * 1024 * 1024
WRITE_SLICE_BYTES = 1024 * 1024
METADATA_ALLOWANCE_BYTES = 4 * 1024 * 1024
MAX_UPLOAD_BYTES = 1 << 50
MAX_NAME_BYTES = 255
IDLE_EXPIRY = timedelta(hours=24)
COMPLETE_KEEP = timedelta(hours=1)

_ADMITTED_PHASES = ("creating", "receiving", "finalizing", "aborting")
_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
_O_STAGE = os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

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
    state = "receiving" if row.phase in ("creating", "aborting") else row.phase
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


def held_identities(*, database: Path | None) -> HeldIdentities:
    """Identities of files owned by unresolved upload intents (raises on unreadable DB)."""
    with storage._tx(database) as db:
        rows = db.execute(
            "SELECT volume_dev, stage_ino FROM web_uploads "
            "WHERE phase != 'complete' AND stage_ino IS NOT NULL"
        ).fetchall()
    return frozenset((r["volume_dev"], r["stage_ino"]) for r in rows)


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


def _require_room(cfg: MediaConfig, mount: VerifiedMount, *, unallocated: int) -> None:
    """available ≥ reserve + not-yet-allocated promised bytes + metadata allowance."""
    if cfg.reserve_bytes is None or mount.free_bytes is None:
        raise _unavailable()
    if mount.free_bytes < cfg.reserve_bytes + unallocated + METADATA_ALLOWANCE_BYTES:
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


# --- create ---------------------------------------------------------------------


class Uploads:
    """Blocking upload operations; callers hold `owner` (and `reconcile` where noted)."""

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

    # Owner-held steps -----------------------------------------------------------

    def create(self, client_id: str, name: str, size: int) -> tuple[UploadView, bool]:
        """Admit one session (returns `(view, created)`); same UUID + inputs is a retry."""
        now = self._now()
        cfg = self._cfg()
        with storage._tx(self._db) as db:
            existing = db.execute(
                "SELECT * FROM web_uploads WHERE client_id = ?", (client_id,)
            ).fetchone()
        if existing is not None:
            row = _row(existing)
            if row.phase != "complete" and (row.name, row.size) != (name, size):
                raise UploadError(409, "client_id_conflict", "Bad request.")
            if row.phase == "creating":
                row = self._finish_creating(cfg, row)
            return view_of(row), False

        place = _open_place(cfg, self._guards, create=True)
        try:
            self._make_room_for_admission(cfg, place, now)
            _require_room(cfg, place.mount, unallocated=size)
            upload_id = storage.new_id()
            pst = os.fstat(place.private_fd)
            row = UploadRow(
                id=upload_id,
                client_id=client_id,
                phase="creating",
                name=name,
                size=size,
                committed=0,
                slot=f"{upload_id}.part",
                volume_dev=pst.st_dev,
                parent_ino=pst.st_ino,
                stage_ino=None,
                target_leaf=None,
                target_mtime_ns=None,
                candidate_id=None,
                error=None,
                updated_at=_iso(now),
                expires_at=_iso(now + IDLE_EXPIRY),
            )
            with storage._tx(self._db, write=True) as db:
                db.execute(
                    "INSERT INTO web_uploads (id, client_id, phase, name, size, committed,"
                    " slot, volume_dev, parent_ino, created_at, updated_at, expires_at)"
                    " VALUES (?, ?, 'creating', ?, ?, 0, ?, ?, ?, ?, ?, ?)",
                    (
                        row.id,
                        client_id,
                        name,
                        size,
                        row.slot,
                        row.volume_dev,
                        row.parent_ino,
                        row.updated_at,
                        row.updated_at,
                        row.expires_at,
                    ),
                )
            row = self._create_slot(place, row)
        finally:
            place.close()
        logger.info("media: upload_admitted")
        return view_of(row), True

    def _make_room_for_admission(
        self, cfg: MediaConfig, place: _Place, now: datetime
    ) -> None:
        """One admitted session. Another admitted upload is never superseded before its
        durable idle expiry (24 h); only an expired private partial is cleaned here."""
        with storage._tx(self._db) as db:
            rows = [
                _row(r)
                for r in db.execute(
                    "SELECT * FROM web_uploads WHERE phase IN "
                    "('creating', 'receiving', 'finalizing', 'aborting')"
                ).fetchall()
            ]
        for row in rows:
            expired = _parse_iso(row.expires_at) <= now
            if row.phase in ("creating", "receiving") and expired:
                _check_place(place, row)
                self._abort_private(place, row)
                continue
            raise UploadError(
                409,
                "upload_busy",
                "Another file is still being added.",
                retry_after=5,
            )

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
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_size != 0
            or st.st_dev != row.volume_dev
            or stat.S_IMODE(st.st_mode) != 0o600
        ):
            os.close(fd)
            raise _integrity()
        return fd

    def _finish_creating(self, cfg: MediaConfig, row: UploadRow) -> UploadRow:
        place = _open_place(cfg, self._guards)
        try:
            return self._create_slot(place, row)
        finally:
            place.close()

    # Chunks -----------------------------------------------------------------------

    def begin_chunk(self, upload_id: str, offset: int, length: int) -> ChunkWriter:
        """Pre-receive checks: mount, row, offset, range, identity, tail, and room."""
        cfg = self._cfg()
        row = read_upload(upload_id, database=self._db)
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
            st = _settle_tail(fd, row.committed)
            allocated = _allocated_prefix(st, row.committed, _block_size(fd))
            _require_room(cfg, place.mount, unallocated=row.size - allocated)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            place.close()
            raise
        return ChunkWriter(self, row, place, fd, offset, length)

    # Complete -----------------------------------------------------------------------

    def commit_intent(self, upload_id: str) -> UploadRow:
        """Owner-held: verified full stage → durable `finalizing` intent with expected tuple."""
        row = read_upload(upload_id, database=self._db)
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

    def settle_handoff(self, row: UploadRow, mount: VerifiedMount) -> UploadRow:
        """Reconcile + owner held: rename stage into incoming/ (no replace) and register.

        Decision table on the durable finalizing observation:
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
                    _require_room(cfg, mount, unallocated=0)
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
        """One transaction: insert the exact group whose video is our inode, mark complete."""
        own = (row.volume_dev, row.stage_ino)
        held = held_identities(database=self._db) - {own}
        scan = scan_incoming(mount, held=held)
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
        for members in (group.members, (group.primary,)):
            try:
                with storage._tx(self._db, write=True) as db:
                    current = _load(db, row.id)
                    if current is None or current.phase != "finalizing":
                        raise _busy()
                    if _identity_owned(db, members):
                        raise sqlite3.IntegrityError("member owned")
                    candidate_id = storage.insert_observing_group(
                        db,
                        source_relpath=group.primary.relpath,
                        files=_observing_inputs(members),
                        now=now,
                    )
                    db.execute(
                        "UPDATE web_uploads SET phase = 'complete', candidate_id = ?,"
                        " name = NULL, size = NULL, committed = NULL, error = NULL,"
                        " updated_at = ?, expires_at = ? WHERE id = ?",
                        (
                            candidate_id,
                            now,
                            _iso(self._now() + COMPLETE_KEEP),
                            row.id,
                        ),
                    )
                break
            except sqlite3.IntegrityError:
                continue
        else:
            return self._record_issue(row, "busy")
        logger.info("media: upload_handoff_complete")
        loaded = read_upload(row.id, database=self._db)
        assert loaded is not None
        return loaded

    def _record_issue(self, row: UploadRow, issue: str) -> UploadRow:
        if row.error != issue:
            logger.warning("media: upload_handoff_blocked reason=%s", issue)
            with storage._tx(self._db, write=True) as db:
                db.execute(
                    "UPDATE web_uploads SET error = ? WHERE id = ? AND phase = 'finalizing'",
                    (issue, row.id),
                )
        loaded = read_upload(row.id, database=self._db)
        assert loaded is not None
        return loaded

    def complete(self, upload_id: str) -> UploadRow:
        """Commit the intent under owner, then settle under reconcile → owner when free."""
        if not self.owner.acquire(blocking=False):
            raise _busy()
        try:
            row = self.commit_intent(upload_id)
        finally:
            self.owner.release()
        if row.phase == "complete":
            return row
        if not self.reconcile.acquire(blocking=False):
            return row  # the next reconcile pass settles the durable intent first
        try:
            if not self.owner.acquire(blocking=False):
                return row
            try:
                return self._settle_one(upload_id)
            finally:
                self.owner.release()
        finally:
            self.reconcile.release()

    def _settle_one(self, upload_id: str) -> UploadRow:
        row = read_upload(upload_id, database=self._db)
        if row is None:
            raise _not_found()
        if row.phase != "finalizing":
            return row
        result, mount = self._guards(self._cfg()).open_verified()
        if not result.ok or mount is None:
            raise _unavailable()
        with mount:
            return self.settle_handoff(row, mount)

    # Abort / expiry -------------------------------------------------------------------

    def _abort_private(self, place: _Place, row: UploadRow) -> None:
        """Durable cleanup flag, verified unlink of our own slot, parent sync, row delete."""
        if row.phase != "aborting":
            _update(self._db, row.id, row.phase, phase="aborting")
        st = _lstat(place.private_fd, row.slot)
        if st is not None:
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or st.st_dev != row.volume_dev
                or (row.stage_ino is not None and st.st_ino != row.stage_ino)
            ):
                raise _integrity()
            os.unlink(row.slot, dir_fd=place.private_fd)
        _strict_sync(place.private_fd)
        _delete_row(self._db, row.id)
        logger.info("media: upload_aborted")

    def abort(self, upload_id: str) -> None:
        """Verified abort; finalizing with the file already in incoming/ must finish instead."""
        row = read_upload(upload_id, database=self._db)
        if row is None:
            return
        if row.phase == "complete":
            raise UploadError(409, "already_complete", "This upload already finished.")
        if row.phase == "finalizing":
            if not self.reconcile.acquire(blocking=False):
                raise _busy()
            try:
                if not self.owner.acquire(blocking=False):
                    raise _busy()
                try:
                    self._abort_or_finish_finalizing(upload_id)
                finally:
                    self.owner.release()
            finally:
                self.reconcile.release()
            return
        if not self.owner.acquire(blocking=False):
            raise _busy()
        try:
            row = read_upload(upload_id, database=self._db)
            if row is None:
                return
            if row.phase in ("finalizing", "complete"):
                raise _busy()
            place = _open_place(self._cfg(), self._guards, create=True)
            try:
                _check_place(place, row)
                self._abort_private(place, row)
            finally:
                place.close()
        finally:
            self.owner.release()

    def _abort_or_finish_finalizing(self, upload_id: str) -> None:
        row = read_upload(upload_id, database=self._db)
        if row is None:
            return
        if row.phase != "finalizing":
            raise UploadError(409, "already_complete", "This upload already finished.")
        place = _open_place(self._cfg(), self._guards)
        try:
            _check_place(place, row)
            stage = _lstat(place.private_fd, row.slot)
            if stage is not None and stage.st_ino == row.stage_ino:
                self._abort_private(place, row)
                return
            settled = self.settle_handoff(row, place.mount)
        finally:
            place.close()
        if settled.phase == "complete":
            raise UploadError(409, "already_complete", "This upload already finished.")
        raise _integrity()

    # Reconcile pass ----------------------------------------------------------------------

    def reconcile_pass(self) -> HeldIdentities | None:
        """Reconcile lock held: settle handoffs, expire, finish creates; return holds.

        Every recovery decision runs inside the owner lifetime that performs it: rows
        are loaded only after the owner is taken, so a chunk that commits just before
        acquisition is seen at its new offset. A busy owner skips recovery this pass and
        only reads the holds. Returns None when the journal cannot be read (C1 then
        skips discovery).
        """
        if self.owner.acquire(blocking=False):
            try:
                try:
                    rows = self._load_all()
                except sqlite3.Error:
                    logger.warning("media: upload_journal_unreadable")
                    return None
                self._recover_rows(rows)
                return self._holds()
            finally:
                self.owner.release()
        return self._holds()

    def _load_all(self) -> list[UploadRow]:
        with storage._tx(self._db) as db:
            return [_row(r) for r in db.execute("SELECT * FROM web_uploads").fetchall()]

    def _holds(self) -> HeldIdentities | None:
        try:
            return held_identities(database=self._db)
        except sqlite3.Error:
            logger.warning("media: upload_journal_unreadable")
            return None

    def _recover_rows(self, rows: list[UploadRow]) -> None:
        now = self._now()
        cfg = self._cfg()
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
        if not pending:
            return
        try:
            place = _open_place(cfg, self._guards, create=True)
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
        finally:
            place.close()

    def _recover_row(self, place: _Place, row: UploadRow, now: datetime) -> None:
        _check_place(place, row)
        expired = _parse_iso(row.expires_at) <= now
        if row.phase == "aborting":
            self._abort_private(place, row)
        elif row.phase == "creating":
            if expired:
                self._abort_private(place, row)
            else:
                self._create_slot(place, row)
        elif row.phase == "receiving":
            if expired:
                self._abort_private(place, row)
                return
            assert row.committed is not None
            fd = _open_stage(place, row)
            try:
                _settle_tail(fd, row.committed)
            finally:
                os.close(fd)
        elif row.phase == "finalizing":
            stage = _lstat(place.private_fd, row.slot)
            if (
                expired
                and stage is not None
                and row.error in ("name_conflict", "space_reserve")
            ):
                self._abort_private(place, row)
                return
            self.settle_handoff(row, place.mount)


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
    """One counted chunk under the owner lock: bounded `pwrite`s, then fsync + CAS commit."""

    def __init__(
        self,
        uploads: Uploads,
        row: UploadRow,
        place: _Place,
        fd: int,
        offset: int,
        length: int,
    ) -> None:
        self._u = uploads
        self._row = row
        self._place = place
        self._fd = fd
        self.offset = offset
        self.length = length
        self.written = 0
        self._closed = False

    def write(self, data: bytes | bytearray | memoryview) -> None:
        if self.written + len(data) > self.length:
            raise UploadError(400, "body_length_mismatch", "Chunk size did not match.")
        view = memoryview(data)
        while view:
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

    def commit(self) -> int:
        """Exact EOF: fsync then CAS old offset → new; resolve an unknown outcome by re-read."""
        if self.written != self.length:
            raise UploadError(400, "body_length_mismatch", "Chunk size did not match.")
        _strict_sync(self._fd)
        new = self.offset + self.length
        now = self._u._now()
        try:
            with storage._tx(self._u._db, write=True) as db:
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
        except sqlite3.Error:
            current = self._reread()
            if current == new:
                return new
            raise
        return new

    def _reread(self) -> int | None:
        try:
            row = read_upload(self._row.id, database=self._u._db)
        except sqlite3.Error:
            return None
        return None if row is None else row.committed

    def close(self, *, committed: bool) -> None:
        """Settle before releasing: drop an uncommitted tail only when the old offset is known."""
        if self._closed:
            return
        self._closed = True
        try:
            if not committed:
                durable = self._reread()
                if durable == self.offset:
                    os.ftruncate(self._fd, self.offset)
                    _strict_sync(self._fd)
                # unknown outcome: keep the tail; the next begin_chunk settles it from the DB
        finally:
            os.close(self._fd)
            self._place.close()
