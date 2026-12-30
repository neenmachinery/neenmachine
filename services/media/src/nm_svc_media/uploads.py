"""Browser uploads: counted chunks into an inert private partial, then one rename.

```text
create   exclusive `.staging/.web-uploads/.<id>.nmpart`, sync, journal ──→ receiving
chunk    pwrite + fsync, then CAS offset commit ──────────────────────────→ receiving
complete verified full partial, commit its identity and target ─────────→ publishing
         rename (no replace) to incoming/<name>, sync both dirs ─────────→ complete
settle   a `publishing` row (after a crash, at startup or on retry):
           leaf still private with that identity → redo the rename ─────→ complete
           target or a C1 candidate has that identity ──────────────────→ complete
           neither ─────────────────────────────────────────────────────→ outcome_unknown
cancel   by client UUID: durable `canceled` fence, unlink the partial (best effort)
sweep    settle `publishing`; drop idle `receiving` rows; unlink every `.nmpart` in
         the private dir with no receiving or publishing row
```

Only `receiving` rows ever expire. Every other row is a permanent fence for its client
UUID: a create with it returns that row's state, never a new session.

A partial is never importable by name, in any release: while it receives it is a
dot-file with a non-media extension, and C1 discovery (every release) ignores dot-files
and takes only video and subtitle extensions. Wherever a user, Finder, a restore, a
downgrade, or a drive move puts it, it stays inert; only a user renaming it to a video
name makes it media, which is their explicit choice. The rename at `complete` publishes
an already complete, synced file under its real name; ordinary C1 discovery imports it.
No hold, handoff, or tombstone exists.

Locks: `owner` guards every journal decision and is held only for short disk and SQLite
steps, never while waiting for network bytes. `body` admits one chunk body at a time;
admitted sessions are not limited, so an orphan session never blocks a new upload.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import sqlite3
import stat
import threading
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import storage
from .config import MediaConfig
from .discovery import classify_filename
from .fs import PosixMediaFilesystem
from .model import MediaError, validate_hex32_id
from .mount import MountGuard, VerifiedMount

logger = logging.getLogger("nm_core.media")

PRIVATE_DIR = ".web-uploads"
PARTIAL_SUFFIX = ".nmpart"
MAX_CHUNK_BYTES = 8 * 1024 * 1024
WRITE_SLICE_BYTES = 1024 * 1024
METADATA_ALLOWANCE_BYTES = 4 * 1024 * 1024
MAX_UPLOAD_BYTES = 1 << 50
MAX_NAME_BYTES = 255
IDLE_EXPIRY = timedelta(hours=24)
COMPLETE_KEEP = timedelta(hours=1)
OWNER_WAIT_SECONDS = 5.0

_PARTIAL_NAME = re.compile(r"\.[0-9a-f]{32}\.nmpart")
_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
_O_STAGE = os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

UPLOAD_OWNER = threading.Lock()
"""Process-wide owner of every upload journal decision (short critical sections)."""
UPLOAD_BODY = threading.Lock()
"""Process-wide slot for the one chunk body being received."""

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


def _unavailable() -> UploadError:
    return UploadError(503, "media_unavailable", "Media storage is not available.")


def _owner_busy() -> UploadError:
    return UploadError(
        503,
        "upload_owner_busy",
        "Another upload step is running. Try again.",
        retry_after=1,
    )


def _no_room() -> UploadError:
    return UploadError(507, "space_reserve", "Not enough room to add this file.")


def _integrity() -> UploadError:
    return UploadError(409, "upload_integrity", "The partial upload changed on disk.")


def _not_found() -> UploadError:
    return UploadError(404, "upload_not_found", "This upload is no longer available.")


def _canceled() -> UploadError:
    return UploadError(410, "upload_canceled", "This upload was canceled.")


def partial_name(upload_id: str) -> str:
    return f".{upload_id}{PARTIAL_SUFFIX}"


@dataclass(frozen=True, slots=True)
class UploadRow:
    id: str
    client_id: str
    phase: str
    name: str | None
    size: int | None
    committed: int | None
    volume_dev: int | None
    file_ino: int | None
    mtime_ns: int | None
    final_leaf: str | None
    candidate_id: str | None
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


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _row(r: sqlite3.Row) -> UploadRow:
    return UploadRow(**{k: r[k] for k in UploadRow.__slots__})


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
            or unicodedata.category(ch) in ("Cc", "Cf", "Co")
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


# --- journal -----------------------------------------------------------------


_CANDIDATE_OF = (
    "SELECT c.id FROM web_uploads w JOIN candidate_files f ON "
    + storage.UPLOAD_CANDIDATE_MATCH
    + " JOIN candidates c ON c.id = f.candidate_id WHERE w.id = ?"
    " ORDER BY c.first_seen_at, c.id LIMIT 1"
)
"""The candidate C1 made for a published upload: the identity recorded before rename."""


def _load(db: sqlite3.Connection, upload_id: str) -> UploadRow | None:
    r = db.execute("SELECT * FROM web_uploads WHERE id = ?", (upload_id,)).fetchone()
    return None if r is None else _row(r)


def read_view(upload_id: str, *, database: Path | None) -> UploadView:
    """The session as the browser sees it; a canceled or unknown id is refused."""
    with storage._tx(database) as db:
        row = _load(db, upload_id)
        if row is None:
            raise _not_found()
        return _view(db, row)


def _view(db: sqlite3.Connection, row: UploadRow) -> UploadView:
    if row.phase == "canceled":
        raise _canceled()
    candidate_id = row.candidate_id
    if row.phase == "complete" and candidate_id is None:
        hit = db.execute(_CANDIDATE_OF, (row.id,)).fetchone()
        candidate_id = None if hit is None else hit[0]
    done = row.phase != "receiving"
    return UploadView(
        id=row.id,
        state=row.phase,
        size=None if done else row.size,
        offset=None if done else row.committed,
        expires_at=row.expires_at,
        candidate_id=candidate_id,
    )


def _bare_view(row: UploadRow) -> UploadView:
    """A receiving session's view without a database read."""
    return UploadView(
        id=row.id,
        state=row.phase,
        size=row.size,
        offset=row.committed,
        expires_at=row.expires_at,
        candidate_id=None,
    )


def _promised(db: sqlite3.Connection, *, besides: str | None) -> int:
    """Bytes other receiving sessions may still write (their unconfirmed remainder)."""
    r = db.execute(
        "SELECT coalesce(sum(size - committed), 0) FROM web_uploads"
        " WHERE phase = 'receiving' AND id IS NOT ?",
        (besides,),
    ).fetchone()
    return int(r[0])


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
) -> _Place | None:
    """The verified volume and its private upload directory (no-follow, same device).

    None when the directory does not exist and `create` is false.
    """
    result, mount = guard_factory(cfg).open_verified()
    if not result.ok or mount is None:
        raise _unavailable()
    staging_fd = mount.child_fds[".staging"]
    try:
        try:
            fd = os.open(PRIVATE_DIR, _O_DIR, dir_fd=staging_fd)
        except FileNotFoundError:
            if not create:
                mount.close()
                return None
            os.mkdir(PRIVATE_DIR, 0o700, dir_fd=staging_fd)
            os.fsync(staging_fd)
            fd = os.open(PRIVATE_DIR, _O_DIR, dir_fd=staging_fd)
        st = os.fstat(fd)
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_dev != mount.root_dev
            or stat.S_IMODE(st.st_mode) != 0o700
        ):
            os.close(fd)
            mount.close()
            raise _integrity()
    except OSError:
        mount.close()
        raise _unavailable() from None
    return _Place(mount=mount, private_fd=fd)


def _require_place(cfg: MediaConfig, guard_factory: MountGuardFactory) -> _Place:
    place = _open_place(cfg, guard_factory)
    if place is None:
        raise _integrity()
    return place


def _open_partial(place: _Place, row: UploadRow) -> int:
    """Open the recorded partial and verify identity, type, links, and mode."""
    try:
        fd = os.open(partial_name(row.id), _O_STAGE, dir_fd=place.private_fd)
    except FileNotFoundError:
        raise _integrity() from None
    except OSError:
        raise _integrity() from None
    st = os.fstat(fd)
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_nlink != 1
        or (st.st_dev, st.st_ino) != (row.volume_dev, row.file_ino)
        or stat.S_IMODE(st.st_mode) != 0o600
    ):
        os.close(fd)
        raise _integrity()
    return fd


def _settle_tail(fd: int, committed: int) -> None:
    """Make the file length equal the durable offset; a short file is an integrity error."""
    size = os.fstat(fd).st_size
    if size < committed:
        raise _integrity()
    if size > committed:
        os.ftruncate(fd, committed)
        os.fsync(fd)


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


def _unlink_partial(private_fd: int, name: str) -> bool:
    """Unlink one regular `.nmpart` name in the private dir; anything else is kept."""
    if not _PARTIAL_NAME.fullmatch(name):
        return False
    try:
        st = os.lstat(name, dir_fd=private_fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        os.unlink(name, dir_fd=private_fd)
        return True
    except FileNotFoundError:
        return False


def _identity(dir_fd: int, name: str) -> tuple[int, int, int, int] | None:
    """(dev, ino, size, mtime_ns) of a single-link regular file at `name` (no-follow)."""
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _recorded(row: UploadRow) -> tuple[int, int, int, int]:
    assert row.volume_dev is not None and row.file_ino is not None
    assert row.size is not None and row.mtime_ns is not None
    return (row.volume_dev, row.file_ino, row.size, row.mtime_ns)


COLLISION_NAMES = 99


def _collision_name(name: str, n: int) -> str:
    """`<stem> (n).<ext>` for a target already taken, the stem cut to fit the leaf limit."""
    stem, _, ext = name.rpartition(".")
    tag = f" ({n}).{ext}"
    while len((stem + tag).encode("utf-8")) > MAX_NAME_BYTES:
        stem = stem[:-1]
    return stem.rstrip() + tag


def _targets(name: str) -> Iterator[str]:
    """The names a publish may use, in order: the sent name, then its collision names."""
    yield name
    for n in range(2, COLLISION_NAMES + 2):
        yield _collision_name(name, n)


def _name_taken(incoming_fd: int, name: str) -> bool:
    return any(_leaf_key(n) == _leaf_key(name) for n in os.listdir(incoming_fd))


def _leaf_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


# --- the authority ------------------------------------------------------------------


class UploadAuthority:
    """The one owner of every upload journal decision.

    Each public step takes `owner`, reads the row fresh inside it, decides, acts on the
    disk, and commits before it releases. `chunk` additionally takes the `body` slot for
    the returned `ChunkWriter`'s lifetime and re-takes `owner` only for its commit.
    """

    def __init__(
        self,
        *,
        config_loader: Callable[[], MediaConfig],
        mount_guard_factory: MountGuardFactory,
        database: Path | None,
        owner: threading.Lock = UPLOAD_OWNER,
        body: threading.Lock = UPLOAD_BODY,
        now_fn: Callable[[], datetime] = _now,
    ) -> None:
        self._cfg = config_loader
        self._guards = mount_guard_factory
        self._db = database
        self.owner = owner
        self.body = body
        self._now = now_fn

    @contextmanager
    def _owned(self) -> Iterator[None]:
        if not self.owner.acquire(timeout=OWNER_WAIT_SECONDS):
            raise _owner_busy()
        try:
            yield
        finally:
            self.owner.release()

    # create ---------------------------------------------------------------------------

    def create(
        self, client_id: str, *, name: str, size: int
    ) -> tuple[UploadView, bool]:
        """Admit one session (returns `(view, created)`); the same UUID is a retry.

        A known UUID is never admitted again: it returns its session's state (a
        `publishing` one is settled first), and a canceled one is refused (410), so a
        create delivered after its cancel creates nothing.
        """
        with self._owned():
            with storage._tx(self._db) as db:
                r = db.execute(
                    "SELECT * FROM web_uploads WHERE client_id = ?", (client_id,)
                ).fetchone()
                promised = _promised(db, besides=None)
            if r is not None:
                row = _row(r)
                if row.phase == "receiving" and (row.name, row.size) != (name, size):
                    raise UploadError(409, "client_id_conflict", "Bad request.")
                if row.phase == "publishing":
                    self._settle_publishing(row)
                return read_view(row.id, database=self._db), False
            cfg = self._cfg()
            place = _open_place(cfg, self._guards, create=True)
            assert place is not None
            try:
                _require_room(
                    cfg, place.mount.sample_free(), unallocated=promised + size
                )
                upload_id = storage.new_id()
                ino = self._make_partial(place, upload_id)
                now = self._now()
                try:
                    with storage._tx(self._db, write=True) as db:
                        db.execute(
                            "INSERT INTO web_uploads (id, client_id, phase, name, size,"
                            " committed, volume_dev, file_ino, updated_at, expires_at)"
                            " VALUES (?, ?, 'receiving', ?, ?, 0, ?, ?, ?, ?)",
                            (
                                upload_id,
                                client_id,
                                name,
                                size,
                                place.mount.root_dev,
                                ino,
                                _iso(now),
                                _iso(now + IDLE_EXPIRY),
                            ),
                        )
                        view = _view(db, _load(db, upload_id))  # type: ignore[arg-type]
                except sqlite3.Error:
                    # Without its row the partial is an orphan the sweep would remove.
                    _unlink_partial(place.private_fd, partial_name(upload_id))
                    raise
            finally:
                place.close()
        logger.info("media: upload_admitted")
        return view, True

    @staticmethod
    def _make_partial(place: _Place, upload_id: str) -> int:
        try:
            fd = os.open(
                partial_name(upload_id),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=place.private_fd,
            )
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise _no_room() from None
            raise _unavailable() from None
        try:
            os.fchmod(fd, 0o600)
            os.fsync(fd)
            ino = os.fstat(fd).st_ino
        finally:
            os.close(fd)
        os.fsync(place.private_fd)
        return ino

    # chunk ----------------------------------------------------------------------------

    def chunk(self, upload_id: str, *, offset: int, length: int) -> ChunkWriter:
        """Admit one chunk body before any byte is read: body slot, row, range, room."""
        if not self.body.acquire(blocking=False):
            raise UploadError(
                409,
                "upload_busy",
                "Another file is being sent. Try again.",
                retry_after=1,
            )
        try:
            with self._owned():
                with storage._tx(self._db) as db:
                    row = _load(db, upload_id)
                    promised = _promised(db, besides=upload_id)
                row = self._receiving(row)
                assert row.size is not None and row.committed is not None
                if offset != row.committed:
                    raise UploadError(
                        409,
                        "offset_mismatch",
                        "Upload position changed.",
                        offset=row.committed,
                    )
                if offset + length > row.size:
                    raise UploadError(
                        400, "invalid_range", "Chunk is outside the file."
                    )
                cfg = self._cfg()
                place = _require_place(cfg, self._guards)
                fd = -1
                try:
                    fd = _open_partial(place, row)
                    _settle_tail(fd, row.committed)
                    writer = ChunkWriter(
                        self, cfg, row, place, fd, offset, length, promised
                    )
                    writer.require_room()
                    self._touch(row.id)
                except BaseException:
                    if fd >= 0:
                        os.close(fd)
                    place.close()
                    raise
        except BaseException:
            self.body.release()
            raise
        return writer

    def _touch(self, upload_id: str) -> None:
        """An admitted PATCH restarts the idle deadline (its commit does again)."""
        now = self._now()
        with storage._tx(self._db, write=True) as db:
            db.execute(
                "UPDATE web_uploads SET updated_at = ?, expires_at = ?"
                " WHERE id = ? AND phase = 'receiving'",
                (_iso(now), _iso(now + IDLE_EXPIRY), upload_id),
            )

    @staticmethod
    def _receiving(row: UploadRow | None) -> UploadRow:
        if row is None:
            raise _not_found()
        if row.phase == "canceled":
            raise _canceled()
        if row.phase != "receiving":
            raise UploadError(409, "already_complete", "This upload already finished.")
        return row

    # complete ---------------------------------------------------------------------------

    def complete(self, upload_id: str) -> UploadView:
        """Publish the verified full partial under its real name in `incoming/`.

        The partial's identity and target name commit first (`publishing`); then the
        exclusive same-device rename runs, both directories are synced, and the row
        becomes `complete`. A crash anywhere in between leaves `publishing`, which
        `_settle` resolves from the disk and C1's candidates, never by a new upload.
        """
        with self._owned():
            with storage._tx(self._db) as db:
                row = _load(db, upload_id)
            if row is not None and row.phase == "publishing":
                row = self._settle_publishing(row)
            if row is not None and row.phase in ("complete", "outcome_unknown"):
                return read_view(row.id, database=self._db)
            row = self._receiving(row)
            assert row.size is not None and row.name is not None
            if row.committed != row.size:
                raise UploadError(
                    409,
                    "incomplete_upload",
                    "The file is not fully sent yet.",
                    offset=row.committed,
                )
            place = _require_place(self._cfg(), self._guards)
            try:
                fd = _open_partial(place, row)
                try:
                    st = os.fstat(fd)
                    if st.st_size != row.size:
                        raise _integrity()
                    os.fsync(fd)
                finally:
                    os.close(fd)
                with storage._tx(self._db, write=True) as db:
                    db.execute(
                        "UPDATE web_uploads SET phase = 'publishing', mtime_ns = ?,"
                        " final_leaf = name, updated_at = ?"
                        " WHERE id = ? AND phase = 'receiving'",
                        (st.st_mtime_ns, _iso(self._now()), row.id),
                    )
                    publishing = _load(db, row.id)
                assert publishing is not None and publishing.phase == "publishing"
                row = self._settle(place, publishing)
            finally:
                place.close()
            view = read_view(row.id, database=self._db)
        logger.info("media: upload_%s", row.phase)
        return view

    def _settle_publishing(self, row: UploadRow) -> UploadRow:
        place = _open_place(self._cfg(), self._guards, create=True)
        assert place is not None
        try:
            return self._settle(place, row)
        finally:
            place.close()

    def _settle(self, place: _Place, row: UploadRow) -> UploadRow:
        """Resolve one `publishing` row by the identity and target it recorded.

        The leaf still private with that identity: (re)do the rename; a target taken by
        another file moves the recorded target to the next collision name (committed
        before that rename) and tries again. Every name taken: terminal
        `outcome_unknown`, the leaf kept. The target in `incoming/`, or a C1 candidate,
        with that identity: `complete`. Neither: terminal `outcome_unknown`. The row
        never returns to `receiving`, so its UUID is never admitted again.
        """
        assert row.phase == "publishing" and row.name is not None
        assert row.final_leaf is not None
        incoming_fd = place.mount.child_fds["incoming"]
        ident = _recorded(row)
        slot = partial_name(row.id)
        try:
            if _identity(place.private_fd, slot) == ident:
                if not self._publish(place, row, slot):
                    logger.warning("media: upload_names_exhausted")
                    return self._resolve(row, "outcome_unknown")
            elif _identity(incoming_fd, row.final_leaf) != ident and not (
                self._has_candidate(row)
            ):
                return self._resolve(row, "outcome_unknown")
            os.fsync(incoming_fd)
            os.fsync(place.private_fd)
        except OSError:
            raise _unavailable() from None
        return self._resolve(row, "complete")

    def _publish(self, place: _Place, row: UploadRow, slot: str) -> bool:
        """Rename the private leaf to the first free target; False if none is free."""
        incoming_fd = place.mount.child_fds["incoming"]
        recorded = row.final_leaf
        for target in _targets(row.name):
            if _name_taken(incoming_fd, target):
                continue
            if target != recorded:
                with storage._tx(self._db, write=True) as db:
                    db.execute(
                        "UPDATE web_uploads SET final_leaf = ?, updated_at = ?"
                        " WHERE id = ? AND phase = 'publishing'",
                        (target, _iso(self._now()), row.id),
                    )
                recorded = target
            try:
                PosixMediaFilesystem().rename_exclusive(
                    place.private_fd, slot, incoming_fd, target
                )
            except FileExistsError:
                continue
            return True
        return False

    def _has_candidate(self, row: UploadRow) -> bool:
        with storage._tx(self._db) as db:
            return db.execute(_CANDIDATE_OF, (row.id,)).fetchone() is not None

    def _resolve(self, row: UploadRow, phase: str) -> UploadRow:
        """Commit a `publishing` row's outcome; `complete` records C1's candidate if any."""
        now = self._now()
        with storage._tx(self._db, write=True) as db:
            if phase == "complete":
                # The sent name stays only when a collision renamed the file: C1
                # parses that file under it (`storage.renamed_upload_name`).
                db.execute(
                    "UPDATE web_uploads SET phase = 'complete',"
                    " name = CASE WHEN final_leaf = name THEN NULL ELSE name END,"
                    " committed = NULL, updated_at = ?, expires_at = ?,"
                    f" candidate_id = ({_CANDIDATE_OF})"
                    " WHERE id = ? AND phase = 'publishing'",
                    (_iso(now), _iso(now + COMPLETE_KEEP), row.id, row.id),
                )
            else:
                db.execute(
                    "UPDATE web_uploads SET phase = 'outcome_unknown', name = NULL,"
                    " committed = NULL, updated_at = ? WHERE id = ? AND phase = 'publishing'",
                    (_iso(now), row.id),
                )
            done = _load(db, row.id)
        assert done is not None
        if phase == "outcome_unknown":
            logger.warning("media: upload_outcome_unknown")
        return done

    # cancel ---------------------------------------------------------------------------

    def cancel(self, client_id: str) -> None:
        """Fence the client UUID as `canceled`, admitted or not, then drop its partial.

        The fence commits first and is never expired, so a create with this UUID that
        arrives later is refused. A published (or possibly published) upload is not
        canceled: 409 `already_complete` or `outcome_unknown`. Removing the partial is
        best effort: the sweep removes any leftover.
        """
        with self._owned():
            with storage._tx(self._db) as db:
                r = db.execute(
                    "SELECT * FROM web_uploads WHERE client_id = ?", (client_id,)
                ).fetchone()
            row = None if r is None else _row(r)
            if row is not None and row.phase == "publishing":
                row = self._settle_publishing(row)
            if row is not None and row.phase == "complete":
                raise UploadError(
                    409, "already_complete", "This upload already finished."
                )
            if row is not None and row.phase == "outcome_unknown":
                raise UploadError(
                    409, "outcome_unknown", "This file may already be in your library."
                )
            if row is not None and row.phase == "canceled":
                return
            now = self._now()
            with storage._tx(self._db, write=True) as db:
                if row is None:
                    db.execute(
                        "INSERT INTO web_uploads (id, client_id, phase, updated_at,"
                        " expires_at) VALUES (?, ?, 'canceled', ?, ?)",
                        (
                            storage.new_id(),
                            client_id,
                            _iso(now),
                            _iso(now + IDLE_EXPIRY),
                        ),
                    )
                else:
                    db.execute(
                        "UPDATE web_uploads SET phase = 'canceled', name = NULL,"
                        " size = NULL, committed = NULL, updated_at = ?, expires_at = ?"
                        " WHERE id = ? AND phase = 'receiving'",
                        (_iso(now), _iso(now + IDLE_EXPIRY), row.id),
                    )
            logger.info("media: upload_canceled")
            if row is not None:
                try:
                    place = _open_place(self._cfg(), self._guards)
                except UploadError:
                    return
                if place is not None:
                    try:
                        if _unlink_partial(place.private_fd, partial_name(row.id)):
                            os.fsync(place.private_fd)
                    except OSError:
                        pass
                    finally:
                        place.close()

    # sweep ----------------------------------------------------------------------------

    def sweep(self) -> int:
        """Settle `publishing` rows, drop idle `receiving` rows and receiving rows whose
        partial is gone, then unlink every regular `.<id>.nmpart` file in the private
        dir that no receiving, publishing, or outcome_unknown row owns. Returns names
        removed.

        Runs at startup and on the scheduler tick. Only `receiving` rows expire; every
        other row stays as its UUID's fence. Touches only `.nmpart` names in the
        private dir. While a PATCH holds the body slot (from admission through its
        commit and tail settlement) the receiving and orphan pass waits for the next
        tick, so a partial in use is never expired or unlinked.
        """
        idle = self.body.acquire(blocking=False)
        try:
            return self._sweep(receiving=idle)
        finally:
            if idle:
                self.body.release()

    def _sweep(self, *, receiving: bool) -> int:
        removed = 0
        gone: list[str] = []
        with self._owned():
            with storage._tx(self._db, write=True) as db:
                if receiving:
                    db.execute(
                        "DELETE FROM web_uploads WHERE phase = 'receiving'"
                        " AND expires_at <= ?",
                        (_iso(self._now()),),
                    )
                pending = [
                    _row(r)
                    for r in db.execute(
                        "SELECT * FROM web_uploads WHERE phase = 'publishing'"
                    ).fetchall()
                ]
            place = _open_place(self._cfg(), self._guards, create=bool(pending))
            if place is None:
                if receiving:
                    live = self._open_rows()
                    gone = [r.id for r in live if r.phase == "receiving"]
            else:
                try:
                    for row in pending:
                        try:
                            self._settle(place, row)
                        except UploadError:
                            pass  # stays `publishing` (its leaf kept) until it can settle
                    if not receiving:
                        return 0
                    live = self._open_rows()
                    gone = [
                        r.id
                        for r in live
                        if r.phase == "receiving"
                        and not self._partial_matches(place, r)
                    ]
                    keep = {partial_name(r.id) for r in live if r.id not in gone}
                    removed = sum(
                        _unlink_partial(place.private_fd, n)
                        for n in os.listdir(place.private_fd)
                        if n not in keep
                    )
                    if removed:
                        os.fsync(place.private_fd)
                finally:
                    place.close()
            if gone:
                with storage._tx(self._db, write=True) as db:
                    db.executemany(
                        "DELETE FROM web_uploads WHERE id = ? AND phase = 'receiving'",
                        [(g,) for g in gone],
                    )
        if removed or gone:
            logger.info("media: upload_sweep removed=%d dropped=%d", removed, len(gone))
        return removed

    def _open_rows(self) -> list[UploadRow]:
        """Rows that own a private partial: `receiving`, `publishing`, and the
        `outcome_unknown` that kept its leaf (every target name was taken)."""
        with storage._tx(self._db) as db:
            return [
                _row(r)
                for r in db.execute(
                    "SELECT * FROM web_uploads"
                    " WHERE phase IN ('receiving', 'publishing', 'outcome_unknown')"
                ).fetchall()
            ]

    def now_iso(self) -> str:
        """The authority's clock as stored in the journal (for display windows)."""
        return _iso(self._now())

    @staticmethod
    def _partial_matches(place: _Place, row: UploadRow) -> bool:
        try:
            st = os.lstat(partial_name(row.id), dir_fd=place.private_fd)
        except FileNotFoundError:
            return False
        return stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == (
            row.volume_dev,
            row.file_ino,
        )


class ChunkWriter:
    """One counted chunk: bounded `pwrite`s, each after a fresh room check, then fsync
    and a CAS commit under the owner. `close` settles the tail and frees the body slot."""

    def __init__(
        self,
        authority: UploadAuthority,
        cfg: MediaConfig,
        row: UploadRow,
        place: _Place,
        fd: int,
        offset: int,
        length: int,
        promised: int,
    ) -> None:
        self._a = authority
        self._cfg = cfg
        self._row = row
        self._place = place
        self._fd = fd
        self._block = _block_size(fd)
        self._promised = promised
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
            unallocated=self._promised + self._row.size - allocated,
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
        """Exact EOF: fsync, then CAS old offset → new under the owner. The receipt is
        the row read in the same transaction (or, after an unknown outcome, re-read)."""
        if self.written != self.length:
            raise UploadError(400, "body_length_mismatch", "Chunk size did not match.")
        try:
            os.fsync(self._fd)
        except OSError:
            raise _unavailable() from None
        new = self.offset + self.length
        with self._a._owned():
            now = self._a._now()
            try:
                with storage._tx(self._a._db, write=True) as db:
                    cur = db.execute(
                        "UPDATE web_uploads SET committed = ?, updated_at = ?,"
                        " expires_at = ? WHERE id = ? AND phase = 'receiving'"
                        " AND committed = ?",
                        (
                            new,
                            _iso(now),
                            _iso(now + IDLE_EXPIRY),
                            self._row.id,
                            self.offset,
                        ),
                    )
                    current = _load(db, self._row.id)
                    if cur.rowcount != 1:
                        UploadAuthority._receiving(current)
                        raise _integrity()
                    assert current is not None
                    return _view(db, current)
            except sqlite3.Error:
                current = self._reread()
                if current is not None and current.committed == new:
                    return _bare_view(current)
                raise

    def _reread(self) -> UploadRow | None:
        try:
            with storage._tx(self._a._db) as db:
                return _load(db, self._row.id)
        except sqlite3.Error:
            return None

    def close(self, *, committed: bool) -> None:
        """Settle, then free the body slot: drop an uncommitted tail only when the old
        offset is known durable; an unknown outcome keeps the tail for the next chunk."""
        if self._closed:
            return
        self._closed = True
        try:
            if not committed:
                durable = self._reread()
                if (
                    durable is not None
                    and durable.phase == "receiving"
                    and durable.committed == self.offset
                ):
                    os.ftruncate(self._fd, self.offset)
                    os.fsync(self._fd)
        finally:
            try:
                os.close(self._fd)
                self._place.close()
            finally:
                self._a.body.release()
