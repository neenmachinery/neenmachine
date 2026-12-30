"""Offline media DB steps for uploads, removals, and imports (run with media stopped).

`python -m nm_svc_media.restore_cli --working WORKING.db [--current CURRENT.db]
[--apply] [--quarantine-unresolved] [--retire-unsettled-imports]` (the DB-only
restore) and `python -m nm_svc_media.restore_cli settle [--db MEDIA.db]` (before a
downgrade or a drive move; see `run_settle`).

`WORKING.db` is a copy of the verified backup snapshot that will be installed;
`CURRENT.db` is the preserved pre-restore database (its `-wal`/`-shm` files are read
from the same directory, on a private copy). A backup can predate an upload whose
bytes already sit in `incoming/`: after restore the journal has no row for it, so C1
would take it as a fresh drop. This step compares both journals with the actual tree:

- a file in `incoming/` whose identity any unresolved upload intent (either DB) owns,
  or that an upload tombstone (either DB) matches, is taken out of intake to
  `.staging/.web-uploads/restore-held/` (same volume, exclusive rename, bytes kept);
- no upload hold is dropped: every pending upload of either DB becomes a tombstone in
  the restored DB, wherever its file is now (exact size and mtime for a sealed
  handoff, the inode alone otherwise), however its intake entry was classified, so
  moving that file back into intake later is still never a drop;
- when the current DB is unreadable, every `incoming/` file the snapshot does not
  own is unresolved: exit 2 (keep media stopped) unless `--quarantine-unresolved`
  moves them out of intake too (bytes kept; copy back the ones that were drops);
- the current DB counts as evidence only when it is a media DB (the current schema,
  or a verified media schema from before the upload journal); an empty or unrelated
  SQLite file is unreadable evidence, not an empty journal;
- the working copy must pass integrity, media schema, and foreign key checks before
  anything moves; `--apply` then removes every upload row and derived link from it,
  keeps its tombstones, adds the current DB's and the carried holds, and checks
  integrity and foreign keys again. Private partials stay inert, never swept.
- removal intents are replay authority for deletes: a snapshot intent would act on
  bytes the backup no longer describes. `--apply` strips every removal intent from
  the working copy and marks the library dirty (one Jellyfin rescan). Capture slots
  under `.staging/.web-removals/` (from either DB) stay as they are: they sit outside
  every scan, nothing replays against them, and their bytes are never deleted here;
  the count is printed for the operator.
- C2 runs before C1 at startup and would replay a backup's unfinished import plan
  against today's tree, and a C2 group newer than the backup may be partly captured:
  its captured members sit in `.staging/`, the rest still in `incoming/`, where C1
  would take them as a new, incomplete drop. unfinished imports (queued, staging,
  publishing, blocked on space) are read from both DBs; any of them is refused
  (exit 2) unless `--retire-unsettled-imports`. that flag first moves every intake
  file whose exact recorded identity (device, inode, size, mtime) an unfinished
  group of either DB owns out of intake to the same held directory (bytes kept),
  then moves the backup's unfinished candidates to terminal `conflict` (plan rows
  kept as evidence). captured members stay inert in `.staging/`. names are not
  identities: `classify_intake` resolves every recorded path on the volume itself
  and compares inodes, so a different identity at a recorded path (also through a
  case or normalization alias) is unresolved before any member match; see it for
  the full order. the private directories' parents are synced on every apply
  before anything moves, and each move re-checks the listed entry's inode.
  settled imports and review groups are checked against the tree and the
  mismatches are counted.

Prints counts only (no paths, names, or identifiers). Exit codes, for restore and
settle alike: 0 done and nothing left; 1 work remains (a restore dry run with actions
pending; settle with a pending upload, an unresolved removal, or a hold whose file is
found nowhere); 2 keep media stopped, this run changed nothing (restore: unresolved
intake without `--quarantine-unresolved`, or unfinished imports without
`--retire-unsettled-imports`); 3 error (an apply can stop after moving some files:
keep media stopped and rerun with the same copies).
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from . import storage
from .config import MediaConfig, load_config
from .discovery import Holds, TombstoneState
from .fs import PosixMediaFilesystem
from .mount import MountGuard, VerifiedMount
from .removals import PRIVATE_DIR as REMOVAL_DIR
from .removals import mark_library_dirty, read_intents
from .storage import UPLOAD_TOMBSTONES_DDL, utc_now
from .uploads import PRIVATE_DIR, read_holds

HELD_DIR = "restore-held"
SETTLE_DIR = "settle-held"
_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW

_TOMBSTONE_COLUMNS = (
    "volume_dev",
    "ino",
    "size",
    "mtime_ns",
    "parent_ino",
    "slot",
    "created_at",
)
Tombstone = tuple[int, int, int | None, int | None, int | None, str | None, str]
"""One `upload_tombstones` row; the first four fields are the file's recorded state."""


# (device, inode, size, mtime_ns): the identity a C2 member was recorded with.
Identity = tuple[int, int, int, int]
# A listed intake entry: its name in the listing and the identity it had there.
Entry = tuple[str, Identity]


@dataclass(slots=True)
class Intake:
    """Listed `incoming/` entries by class. Anything not listed stays untouched."""

    held: list[Entry] = field(default_factory=list)  # an upload handoff or partial
    group_inputs: list[Entry] = field(default_factory=list)  # a proven C2 member
    unresolved: list[Entry] = field(default_factory=list)


@dataclass(slots=True)
class Inventory:
    current_readable: bool
    intake: Intake = field(default_factory=Intake)
    carried: set[TombstoneState] = field(default_factory=set)
    """Every pending upload hold of either DB, carried forward as a tombstone."""
    tombstones: set[Tombstone] = field(default_factory=set)
    current_tombstones: set[Tombstone] = field(default_factory=set)
    working_upload_rows: int = 0
    working_removal_rows: int = 0
    removal_slots: int = 0
    unsettled_imports: int = 0
    current_unsettled_imports: int = 0
    settled_mismatches: int = 0


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


_BASE_COLUMNS: dict[str, frozenset[str]] = {
    "candidates": frozenset({"id", "state", "first_seen_at", "version"}),
    "candidate_files": frozenset(
        {
            "candidate_id",
            "kind",
            "current_relpath",
            "source_dev",
            "source_ino",
            "size",
            "mtime_ns",
            "capture_phase",
        }
    ),
    "import_plans": frozenset({"candidate_id"}),
    "imports": frozenset({"id", "candidate_id", "target_relpath"}),
    "delivery_outbox": frozenset({"import_id"}),
}
_UPLOAD_COLUMNS = frozenset({"phase", "volume_dev", "stage_ino"})


def _columns(db: sqlite3.Connection, table: str) -> frozenset[str]:
    return frozenset(r[1] for r in db.execute(f"PRAGMA table_info({table})"))


def media_schema(db: sqlite3.Connection) -> str | None:
    """`current` (has the upload journal), `pre_upload` (a verified media DB from before
    it), or None when this is not a media DB. Only a media DB's journal is evidence."""
    for table, cols in _BASE_COLUMNS.items():
        if not cols <= _columns(db, table):
            return None
    if not _has_table(db, "web_uploads"):
        return "pre_upload"
    if not _UPLOAD_COLUMNS <= _columns(db, "web_uploads"):
        return None
    return "current"


def _read_journal(db: sqlite3.Connection) -> set[TombstoneState]:
    """Each pending upload's hold as a tombstone state: exact for a sealed handoff
    (its size and mtime are recorded), the inode alone otherwise."""
    if media_schema(db) != "current":
        return set()
    rows = db.execute(
        "SELECT volume_dev, stage_ino, phase, size, target_mtime_ns FROM web_uploads"
        " WHERE phase != 'complete' AND stage_ino IS NOT NULL"
    ).fetchall()
    out: set[TombstoneState] = set()
    for dev, ino, phase, size, mtime in rows:
        sealed = phase == "finalizing" and size is not None and mtime is not None
        out.add(
            (int(dev), int(ino), size if sealed else None, mtime if sealed else None)
        )
    return out


def _read_tombstones(db: sqlite3.Connection) -> set[Tombstone]:
    if media_schema(db) != "current" or not _has_table(db, "upload_tombstones"):
        return set()
    rows = db.execute(
        f"SELECT {', '.join(_TOMBSTONE_COLUMNS)} FROM upload_tombstones"
    ).fetchall()
    return {tuple(r) for r in rows}  # type: ignore[misc]


_UNSETTLED = "('queued', 'staging', 'publishing', 'blocked_space')"
# An intake path as a DB recorded it (one name under `incoming/`) and the identity
# recorded there. The name is only a lookup key: what it resolves to on this volume
# (case folding, normalization) decides which entry it is.
Recorded = tuple[str, Identity]


@dataclass(frozen=True, slots=True)
class _Unsettled:
    """Unfinished C2 groups: their count, the recorded identity of every member, and
    every intake path a member was recorded at."""

    groups: int
    members: set[Identity]
    paths: set[Recorded]


@dataclass(frozen=True, slots=True)
class _Evidence:
    """What the preserved current DB knows that the snapshot may not."""

    journal: set[TombstoneState]
    tombstones: set[Tombstone]
    unsettled: _Unsettled


def _unsettled(db: sqlite3.Connection) -> _Unsettled:
    """A captured member is renamed, so its identity is the same inode in `.staging/`;
    its intake name stays in `source_relpath`. An uncaptured one is still at
    `current_relpath`."""
    groups = db.execute(
        f"SELECT count(*) FROM candidates WHERE state IN {_UNSETTLED}"
    ).fetchone()[0]
    rows = db.execute(
        "SELECT f.source_dev, f.source_ino, f.size, f.mtime_ns, f.current_relpath,"
        " f.source_relpath FROM candidate_files f"
        f" JOIN candidates c ON c.id = f.candidate_id WHERE c.state IN {_UNSETTLED}"
    ).fetchall()
    members: set[Identity] = set()
    paths: set[Recorded] = set()
    for dev, ino, size, mtime, current, source in rows:
        ident = (int(dev), int(ino), int(size), int(mtime))
        members.add(ident)
        for rel in (current, source):
            name = _intake_name(rel)
            if name is not None:
                paths.add((name, ident))
    return _Unsettled(int(groups), members, paths)


def _intake_name(relpath: object) -> str | None:
    parts = str(relpath).split("/") if relpath is not None else []
    if len(parts) == 2 and parts[0] == "incoming" and parts[1] not in ("", ".", ".."):
        return parts[1]
    return None


def _read_current(current: Path | None) -> _Evidence | None:
    """Read the preserved current DB on a private copy (WAL included); None if unreadable."""
    if current is None or not current.is_file():
        return None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            for suffix in ("", "-wal", "-shm"):
                src = Path(f"{current}{suffix}")
                if src.exists():
                    shutil.copy2(src, Path(tmp) / f"current.db{suffix}")
            db = sqlite3.connect(Path(tmp) / "current.db")
            try:
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    return None
                # An empty or unrelated SQLite file is not evidence of "no holds".
                if media_schema(db) is None:
                    return None
                return _Evidence(
                    _read_journal(db), _read_tombstones(db), _unsettled(db)
                )
            finally:
                db.close()
        except OSError, sqlite3.Error:
            return None


def _snapshot_groups(db: sqlite3.Connection) -> list[list[Recorded]]:
    """Every snapshot group's members recorded in intake."""
    groups: dict[str, list[Recorded]] = {}
    for cid, rel, dev, ino, size, mtime in db.execute(
        "SELECT candidate_id, current_relpath, source_dev, source_ino, size, mtime_ns"
        " FROM candidate_files"
    ):
        name = _intake_name(rel)
        if name is not None:
            ident = (int(dev), int(ino), int(size), int(mtime))
            groups.setdefault(str(cid), []).append((name, ident))
    return list(groups.values())


def _identity(st: os.stat_result) -> Identity:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _occupant(fd: int, name: str) -> Identity | None:
    """What a recorded name resolves to on this volume (no-follow), if a regular file."""
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError, NotADirectoryError:
        return None
    return _identity(st) if stat.S_ISREG(st.st_mode) else None


def classify_intake(
    incoming_fd: int,
    *,
    unsettled: _Unsettled,
    pending: set[tuple[int, int]],
    tombstones: Holds,
    snapshot_groups: list[list[Recorded]] | None,
) -> Intake:
    """Classify every listed `incoming/` entry by inode, never by name.

    Each recorded path is resolved relative to the verified `incoming` descriptor; the
    entry it resolves to (its occupant) is matched to the listing by device and inode.
    In order: an entry occupying a recorded path that differs from any identity
    recorded there (in either DB) is unresolved (this wins over every match below);
    one occupying a recorded path with the identity of every record there is a
    proven member; an upload handoff's inode or a file an upload tombstone matches
    (its exact state, or its inode alone for a carried hold) is held; an exact member identity at no recorded path is
    a proven renamed member; a member's inode with a changed size or mtime is
    unresolved. With no current DB
    (`snapshot_groups` given) every other entry is unresolved unless it occupies a
    path of a snapshot group whose members all occupy their recorded paths with
    their recorded identities. Everything else is unrelated and stays.
    """
    listed: dict[str, Identity] = {}
    by_inode: dict[tuple[int, int], list[str]] = {}
    for name in sorted(os.listdir(incoming_fd)):
        st = os.stat(name, dir_fd=incoming_fd, follow_symlinks=False)
        if stat.S_ISREG(st.st_mode):
            listed[name] = _identity(st)
            by_inode.setdefault((st.st_dev, st.st_ino), []).append(name)

    def entries(occupant: Identity | None) -> list[str]:
        return by_inode.get(occupant[:2], []) if occupant is not None else []

    expected: dict[str, set[Identity]] = {}
    for name, ident in unsettled.paths:
        expected.setdefault(name, set()).add(ident)
    mismatched: set[str] = set()
    at_path: set[str] = set()
    for name, idents in expected.items():
        occupant = _occupant(incoming_fd, name)
        # A proven member must match every record at this path, from both DBs.
        (at_path if idents == {occupant} else mismatched).update(entries(occupant))
    accepted: set[str] = set()
    for group in snapshot_groups or []:
        occupants = [(_occupant(incoming_fd, name), ident) for name, ident in group]
        if all(occupant == ident for occupant, ident in occupants):
            for occupant, _ident in occupants:
                accepted.update(entries(occupant))
    member_inodes = {ident[:2] for ident in unsettled.members}

    out = Intake()
    for name, ident in listed.items():
        entry = (name, ident)
        if name in mismatched:
            out.unresolved.append(entry)
        elif name in at_path:
            out.group_inputs.append(entry)
        elif ident[:2] in pending or tombstones.tombstoned(_File(*ident)):
            out.held.append(entry)
        elif ident in unsettled.members:
            out.group_inputs.append(entry)
        elif ident[:2] in member_inodes:
            out.unresolved.append(entry)  # an owned inode that changed since
        elif snapshot_groups is not None and name not in accepted:
            out.unresolved.append(entry)
    return out


def _removal_slots(mount: VerifiedMount) -> int:
    try:
        fd = os.open(REMOVAL_DIR, _O_DIR, dir_fd=mount.child_fds[".staging"])
    except FileNotFoundError:
        return 0
    try:
        return len(os.listdir(fd))
    finally:
        os.close(fd)


def _settled_mismatches(mount: VerifiedMount, working: sqlite3.Connection) -> int:
    """Settled files whose recorded identity is not at their recorded path (no-follow)."""
    rows = working.execute(
        "SELECT f.current_relpath, f.source_dev, f.source_ino FROM candidate_files f"
        " JOIN candidates c ON c.id = f.candidate_id WHERE f.capture_phase = 'captured'"
        " AND ((c.state = 'imported' AND c.location = 'movies'"
        " AND f.current_relpath LIKE 'Movies/%')"
        " OR (c.state = 'review' AND c.location = 'review'"
        " AND f.current_relpath LIKE 'review/%'))"
    ).fetchall()
    bad = 0
    for relpath, dev, ino in rows:
        parts = str(relpath).split("/")
        try:
            if len(parts) != 3:
                raise OSError
            fd = os.open(parts[1], _O_DIR, dir_fd=mount.child_fds[parts[0]])
            try:
                st = os.lstat(parts[2], dir_fd=fd)
            finally:
                os.close(fd)
            ok = stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == (dev, ino)
        except OSError:
            ok = False
        bad += not ok
    return bad


def take_inventory(
    mount: VerifiedMount, working: sqlite3.Connection, current: Path | None
) -> Inventory:
    evidence = _read_current(current)
    inv = Inventory(current_readable=evidence is not None)
    if _has_table(working, "web_uploads"):
        inv.working_upload_rows = working.execute(
            "SELECT count(*) FROM web_uploads"
        ).fetchone()[0]
    if _has_table(working, "media_removals"):
        inv.working_removal_rows = working.execute(
            "SELECT count(*) FROM media_removals"
        ).fetchone()[0]
    inv.removal_slots = _removal_slots(mount)
    unsettled = _unsettled(working)
    inv.unsettled_imports = unsettled.groups
    inv.carried = _read_journal(working)
    inv.tombstones = _read_tombstones(working)
    if evidence is not None:
        inv.current_unsettled_imports = evidence.unsettled.groups
        inv.carried |= evidence.journal
        inv.current_tombstones = evidence.tombstones
        inv.tombstones |= evidence.tombstones
        unsettled = _Unsettled(
            unsettled.groups,
            unsettled.members | evidence.unsettled.members,
            unsettled.paths | evidence.unsettled.paths,
        )
    inv.settled_mismatches = _settled_mismatches(mount, working)
    inv.intake = classify_intake(
        mount.child_fds["incoming"],
        unsettled=unsettled,
        pending={(t[0], t[1]) for t in inv.carried},
        tombstones=Holds(tombstones=frozenset(t[:4] for t in inv.tombstones)),
        snapshot_groups=_snapshot_groups(working) if evidence is None else None,
    )
    return inv


def _open_child(parent_fd: int, name: str, root_dev: int) -> int:
    """Open (creating if needed) a private child directory, verify it, then sync the
    parent whether or not this run created it: a rerun after a failed parent sync
    must not move files into a directory entry that may not be durable."""
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        pass
    fd = os.open(name, _O_DIR, dir_fd=parent_fd)
    try:
        if os.fstat(fd).st_dev != root_dev:
            raise OSError("private directory crossed device")
        os.fsync(parent_fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


@dataclass(frozen=True, slots=True)
class _File:
    """A stat'ed file in the shape the hold view matches on."""

    source_dev: int
    source_ino: int
    size: int
    mtime_ns: int


def _quarantine(
    mount: VerifiedMount, held: str, entries: list[tuple[int, str, Identity]]
) -> list[str]:
    """Move each `(dir_fd, name, identity)` into `.staging/.web-uploads/<held>/` (same
    volume, exclusive rename, bytes kept), only while the name still has the identity
    it was classified with; a clash gets a numbered name. Returns the names moved.

    The private directories' parents are synced first on every run (`_open_child`).
    """
    if not entries:
        return []
    private_fd = _open_child(mount.child_fds[".staging"], PRIVATE_DIR, mount.root_dev)
    moved: list[str] = []
    try:
        held_fd = _open_child(private_fd, held, mount.root_dev)
        try:
            fs = PosixMediaFilesystem()
            for dir_fd, name, ident in entries:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or _identity(st) != ident:
                    raise OSError("entry changed since it was classified")
                for n in range(1000):
                    target = name if n == 0 else f"{n}-{name}"
                    try:
                        fs.rename_exclusive(dir_fd, name, held_fd, target)
                        break
                    except FileExistsError:
                        continue
                else:
                    raise OSError("no free name in the held directory")
                os.fsync(dir_fd)
                moved.append(name)
            os.fsync(held_fd)
        finally:
            os.close(held_fd)
    finally:
        os.close(private_fd)
    return moved


def _working_problem(working: sqlite3.Connection) -> str | None:
    try:
        if working.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            return "integrity check failed"
        if media_schema(working) is None:
            return "is not a media database"
        if working.execute("PRAGMA foreign_key_check").fetchall():
            return "foreign key check failed"
    except sqlite3.Error:
        return "is unreadable"
    return None


_PUBLIC = ("incoming", "review", "Movies")


def _walk_dirs(dir_fd: int) -> Iterator[tuple[int, list[tuple[str, os.stat_result]]]]:
    """Each directory under `dir_fd` (no symlinks followed) with its regular files; its
    fd is open only until the next directory is yielded."""
    for _path, _dirs, files, fd in os.fwalk(".", dir_fd=dir_fd, follow_symlinks=False):
        regular = []
        for name in sorted(files):
            st = os.lstat(name, dir_fd=fd)
            if stat.S_ISREG(st.st_mode):
                regular.append((name, st))
        yield fd, regular


def _private_identities(mount: VerifiedMount) -> list[Identity]:
    """Files in the private areas: upload slots, the held directories, removal slots."""
    out: list[Identity] = []
    for area in (PRIVATE_DIR, REMOVAL_DIR):
        try:
            fd = os.open(area, _O_DIR, dir_fd=mount.child_fds[".staging"])
        except FileNotFoundError:
            continue
        try:
            for _fd, regular in _walk_dirs(fd):
                out += [_identity(st) for _name, st in regular]
        finally:
            os.close(fd)
    return out


def run_settle(
    argv: list[str],
    *,
    config_loader: Callable[[], MediaConfig],
    guard_factory: Callable[[MediaConfig], MountGuard],
    out: TextIO,
) -> int:
    """`settle [--db MEDIA.db]`, media stopped: before a downgrade or a drive move.

    Every file in `incoming/`, `review/`, or `Movies/` that an upload tombstone matches,
    or that is a member (device and inode) of an unresolved removal, is moved (by
    identity, exclusive rename, bytes kept) into the private
    `.staging/.web-uploads/settle-held/`, where no release scans. Nothing is dropped
    from either journal. Exit 0 only when no upload is pending, no removal intent is
    left, and every tombstone's file is found in a private area; 1 otherwise (finish
    or cancel the upload, let the removal settle with media running, or resolve a
    removal conflict offline; a tombstone whose file is found nowhere stays
    protected); 3 on error. Prints names and counts only.
    """
    parser = argparse.ArgumentParser(prog="restore_cli settle", add_help=False)
    parser.add_argument("--db", type=Path)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 3
    if args.db is not None and not args.db.is_file():
        print("error: media database missing", file=out)
        return 3
    try:
        holds = read_holds(database=args.db)
        with storage._tx(args.db) as db:
            pending = db.execute(
                "SELECT count(*) FROM web_uploads WHERE phase != 'complete'"
            ).fetchone()[0]
            intents = read_intents(db)
    except sqlite3.Error as exc:
        print(f"error: media database unreadable ({type(exc).__name__})", file=out)
        return 3
    removal_members = {(m.dev, m.ino) for i in intents for m in i.members}
    tombs = Holds(tombstones=holds.tombstones)
    result, mount = guard_factory(config_loader()).open_verified()
    if not result.ok or mount is None:
        print(f"error: media root not verified ({result.reason})", file=out)
        return 3
    moved: list[str] = []
    try:
        with mount:
            for top in _PUBLIC:
                for fd, regular in _walk_dirs(mount.child_fds[top]):
                    # Moved while this directory's fd is still open.
                    moved += _quarantine(
                        mount,
                        SETTLE_DIR,
                        [
                            (fd, name, _identity(st))
                            for name, st in regular
                            if st.st_dev == mount.root_dev
                            and (
                                tombs.tombstoned(_File(*_identity(st)))
                                or (st.st_dev, st.st_ino) in removal_members
                            )
                        ],
                    )
            private = _private_identities(mount)
    except OSError as exc:
        print(f"error: {type(exc).__name__}", file=out)
        return 3
    unresolved = [
        t
        for t in holds.tombstones
        if not any(
            Holds(tombstones=frozenset({t})).tombstoned(_File(*f)) for f in private
        )
    ]
    found_members = {f[:2] for f in private}
    for name in moved:
        print(f"moved: {name}", file=out)
    print(f"moved to quarantine: {len(moved)}", file=out)
    print(f"pending uploads: {pending}", file=out)
    print(f"unresolved holds: {len(unresolved)}", file=out)
    print(f"unresolved removals: {len(intents)}", file=out)
    print(
        f"removal files found nowhere: {len(removal_members - found_members)}",
        file=out,
    )
    return 1 if pending or unresolved or intents else 0


def run_cli(
    argv: list[str],
    *,
    config_loader: Callable[[], MediaConfig] = load_config,
    guard_factory: Callable[[MediaConfig], MountGuard] = MountGuard,
    stdout: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    if argv[:1] == ["settle"]:
        return run_settle(
            argv[1:], config_loader=config_loader, guard_factory=guard_factory, out=out
        )
    parser = argparse.ArgumentParser(prog="restore_cli", add_help=False)
    parser.add_argument("--working", type=Path, required=True)
    parser.add_argument("--current", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--quarantine-unresolved", action="store_true")
    parser.add_argument("--retire-unsettled-imports", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 3
    if not args.working.is_file():
        print("error: working copy missing", file=out)
        return 3
    result, mount = guard_factory(config_loader()).open_verified()
    if not result.ok or mount is None:
        print(f"error: media root not verified ({result.reason})", file=out)
        return 3
    working = sqlite3.connect(args.working)
    try:
        working.execute("PRAGMA foreign_keys = ON")
        # Validate the working copy before any intake move or row change.
        problem = _working_problem(working)
        if problem is not None:
            mount.close()
            print(f"error: working copy {problem}", file=out)
            return 3
        with mount:
            inv = take_inventory(mount, working, args.current)
            print(
                f"current journal: {'readable' if inv.current_readable else 'unreadable'}",
                file=out,
            )
            print(
                f"pending upload handoffs in intake: {len(inv.intake.held)}",
                file=out,
            )
            print(f"unresolved intake entries: {len(inv.intake.unresolved)}", file=out)
            print(f"upload rows to strip: {inv.working_upload_rows}", file=out)
            print(f"removal intents to strip: {inv.working_removal_rows}", file=out)
            print(f"aborted upload partials kept: {len(inv.tombstones)}", file=out)
            print(f"upload holds carried as tombstones: {len(inv.carried)}", file=out)
            print(f"removal slots kept: {inv.removal_slots}", file=out)
            print(f"unfinished imports in backup: {inv.unsettled_imports}", file=out)
            print(
                f"unfinished imports in current: {inv.current_unsettled_imports}",
                file=out,
            )
            print(
                f"unfinished import inputs in intake: {len(inv.intake.group_inputs)}",
                file=out,
            )
            print(
                f"settled files not matching the tree: {inv.settled_mismatches}",
                file=out,
            )
            if inv.intake.unresolved and not args.quarantine_unresolved:
                print(
                    "keep media stopped: intake cannot be classified safely", file=out
                )
                return 2
            unsettled = inv.unsettled_imports or inv.current_unsettled_imports
            if unsettled and not args.retire_unsettled_imports:
                print("keep media stopped: there are unfinished imports", file=out)
                return 2
            # Inputs of unfinished groups leave intake before their authority is
            # retired, so no part of a group can come back as a new drop.
            to_move = (
                inv.intake.held
                + inv.intake.group_inputs
                + (inv.intake.unresolved if args.quarantine_unresolved else [])
            )
            if not args.apply:
                pending = bool(
                    to_move
                    or inv.working_upload_rows
                    or inv.working_removal_rows
                    or inv.carried
                    or unsettled
                )
                return 1 if pending else 0
            incoming_fd = mount.child_fds["incoming"]
            _quarantine(
                mount, HELD_DIR, [(incoming_fd, name, ident) for name, ident in to_move]
            )
        now = utc_now()
        with working:
            # Retire unfinished imports: terminal conflict, so no C2 pass replays them.
            working.execute(
                "UPDATE candidates SET state = 'conflict',"
                " review_reason = 'source_changed', version = version + 1,"
                f" updated_at = ? WHERE state IN {_UNSETTLED}",
                (now,),
            )
            for table in ("web_uploads", "media_links", "media_removals"):
                if _has_table(working, table):
                    working.execute(f"DELETE FROM {table}")
            if _has_table(working, "library_dirty"):
                mark_library_dirty(working, now)
            # Holds survive: an aborted partial is never a drop after restore, and no
            # pending upload's hold is dropped without positive evidence. Each pending
            # hold of either DB becomes a tombstone with no slot to replay, whatever
            # class its intake entry got (held, group input, or unresolved).
            for ddl in UPLOAD_TOMBSTONES_DDL:
                working.execute(ddl)
            working.executemany(
                f"INSERT OR IGNORE INTO upload_tombstones"
                f" ({', '.join(_TOMBSTONE_COLUMNS)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                sorted(inv.current_tombstones, key=repr)
                + [(*t, None, None, now) for t in sorted(inv.carried, key=repr)],
            )
        if working.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            print("error: working copy integrity check failed", file=out)
            return 3
        if working.execute("PRAGMA foreign_key_check").fetchall():
            print("error: working copy foreign key check failed", file=out)
            return 3
        print(f"moved out of intake: {len(to_move)}", file=out)
        print(f"unfinished imports retired: {inv.unsettled_imports}", file=out)
        return 0
    except (OSError, sqlite3.Error) as exc:
        print(f"error: {type(exc).__name__}", file=out)
        return 3
    finally:
        working.close()


def main() -> int:
    from nm_core.config import load_env
    from nm_core.web import REPO_ROOT

    load_env(REPO_ROOT)  # the deploy .env names the media root and volume
    return run_cli(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
