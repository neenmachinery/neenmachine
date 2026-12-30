"""Offline media DB-only restore step for uploads and removals (run with media stopped).

`python -m nm_svc_media.restore_cli --working WORKING.db [--current CURRENT.db]
[--apply] [--quarantine-unresolved]`

`WORKING.db` is a copy of the verified backup snapshot that will be installed;
`CURRENT.db` is the preserved pre-restore database (its `-wal`/`-shm` files are read
from the same directory, on a private copy). A backup can predate an upload whose
bytes already sit in `incoming/`: after restore the journal has no row for it, so C1
would take it as a fresh drop. This step compares both journals with the actual tree:

- a file in `incoming/` whose identity any unresolved upload intent (either DB) owns,
  or whose exact state an aborted-upload tombstone (either DB) records, is taken out
  of intake to `.staging/.web-uploads/restore-held/` (same volume, exclusive rename,
  bytes kept);
- when the current DB is unreadable, every `incoming/` file the snapshot does not
  own is unresolved: exit 2 (keep media stopped) unless `--quarantine-unresolved`
  moves them out of intake too (bytes kept; copy back the ones that were drops);
- the current DB counts as evidence only when it is a media DB (the current schema,
  or a verified media schema from before the upload journal); an empty or unrelated
  SQLite file is unreadable evidence, not an empty journal;
- the working copy must pass integrity, media schema, and foreign key checks before
  anything moves; `--apply` then removes every upload row and derived link from it,
  keeps its tombstones and adds the current DB's, and checks integrity and foreign
  keys again. Private partials stay inert, never swept.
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

Prints counts only (no paths, names, or identifiers). Exit 0 done/clean, 1 dry run
with actions pending, 2 unresolved intake (keep media stopped), 3 error (an apply can
stop after moving some files: keep media stopped and rerun with the same copies).
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from .config import MediaConfig, load_config
from .fs import PosixMediaFilesystem
from .mount import MountGuard, VerifiedMount
from .removals import PRIVATE_DIR as REMOVAL_DIR
from .removals import mark_library_dirty
from .storage import UPLOAD_TOMBSTONES_DDL
from .uploads import PRIVATE_DIR

HELD_DIR = "restore-held"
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
Tombstone = tuple[int, int, int, int, int, str, str]
"""One `upload_tombstones` row; the first four fields are the partial's exact state."""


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


def _read_journal(db: sqlite3.Connection) -> set[tuple[int, int]]:
    if media_schema(db) != "current":
        return set()
    rows = db.execute(
        "SELECT volume_dev, stage_ino FROM web_uploads"
        " WHERE phase != 'complete' AND stage_ino IS NOT NULL"
    ).fetchall()
    return {(int(a), int(b)) for a, b in rows}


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

    journal: set[tuple[int, int]]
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
    aborted: set[Identity],
    snapshot_groups: list[list[Recorded]] | None,
) -> Intake:
    """Classify every listed `incoming/` entry by inode, never by name.

    Each recorded path is resolved relative to the verified `incoming` descriptor; the
    entry it resolves to (its occupant) is matched to the listing by device and inode.
    In order: an entry occupying a recorded path that differs from any identity
    recorded there (in either DB) is unresolved (this wins over every match below);
    one occupying a recorded path with the identity of every record there is a
    proven member; an upload handoff's inode or an aborted
    partial's exact state is held; an exact member identity at no recorded path is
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
        elif ident[:2] in pending or ident in aborted:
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
    pending = _read_journal(working)
    inv.tombstones = _read_tombstones(working)
    if evidence is not None:
        inv.current_unsettled_imports = evidence.unsettled.groups
        pending |= evidence.journal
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
        pending=pending,
        aborted={t[:4] for t in inv.tombstones},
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


def _move_out_of_intake(mount: VerifiedMount, entries: list[Entry]) -> None:
    private_fd = _open_child(mount.child_fds[".staging"], PRIVATE_DIR, mount.root_dev)
    try:
        held_fd = _open_child(private_fd, HELD_DIR, mount.root_dev)
        try:
            fs = PosixMediaFilesystem()
            incoming_fd = mount.child_fds["incoming"]
            for name, ident in entries:
                # The listed entry itself, still the inode it was classified as.
                st = os.stat(name, dir_fd=incoming_fd, follow_symlinks=False)
                if (st.st_dev, st.st_ino) != ident[:2]:
                    raise OSError("intake changed since it was classified")
                fs.rename_exclusive(incoming_fd, name, held_fd, name)
            os.fsync(incoming_fd)
            os.fsync(held_fd)
        finally:
            os.close(held_fd)
    finally:
        os.close(private_fd)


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


def run_cli(
    argv: list[str],
    *,
    config_loader: Callable[[], MediaConfig] = load_config,
    guard_factory: Callable[[MediaConfig], MountGuard] = MountGuard,
    stdout: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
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
                    or unsettled
                )
                return 1 if pending else 0
            _move_out_of_intake(mount, to_move)
        now = (
            datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        )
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
            # Tombstones survive: an aborted partial is never a drop after restore.
            if inv.current_tombstones:
                working.execute(UPLOAD_TOMBSTONES_DDL)
                working.executemany(
                    f"INSERT OR IGNORE INTO upload_tombstones"
                    f" ({', '.join(_TOMBSTONE_COLUMNS)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    sorted(inv.current_tombstones),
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
