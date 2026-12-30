"""Offline media DB-only restore step for uploads and removals (run with media stopped).

`python -m nm_svc_media.restore_cli --working WORKING.db [--current CURRENT.db]
[--apply] [--quarantine-unresolved]`

`WORKING.db` is a copy of the verified backup snapshot that will be installed;
`CURRENT.db` is the preserved pre-restore database (its `-wal`/`-shm` files are read
from the same directory, on a private copy). A backup can predate an upload whose
bytes already sit in `incoming/`: after restore the journal has no row for it, so C1
would take it as a fresh drop. This step compares both journals with the actual tree:

- a file in `incoming/` whose identity any unresolved upload intent (either DB) owns
  is taken out of intake to `.staging/.web-uploads/restore-held/` (same volume,
  exclusive rename, bytes kept);
- when the current DB is unreadable, every `incoming/` file the snapshot does not
  own is unresolved: exit 2 (keep media stopped) unless `--quarantine-unresolved`
  moves them out of intake too (bytes kept; copy back the ones that were drops);
- the current DB counts as evidence only when it is a media DB (the current schema,
  or a verified media schema from before the upload journal); an empty or unrelated
  SQLite file is unreadable evidence, not an empty journal;
- the working copy must pass integrity, media schema, and foreign key checks before
  anything moves; `--apply` then removes every upload row and derived link from it
  and checks integrity and foreign keys again. Private partials stay inert, never swept.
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
  kept as evidence). captured members stay inert in `.staging/`. an intake file
  with an owned device and inode but a changed size or mtime is unresolved, so is any
  other file at an intake path an unfinished member was recorded at (a different
  identity proves neither ownership nor newness), and so is, with an unreadable
  current DB, a file of a backup group that is no longer whole in intake. the
  private directories' parents are synced on every apply before anything moves.
  settled imports and review groups are checked against the tree and the
  mismatches are counted.

Prints counts only (no paths, names, or identifiers). Exit 0 done/clean, 1 dry run
with actions pending, 2 unresolved intake (keep media stopped), 3 error.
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
from .uploads import PRIVATE_DIR

HELD_DIR = "restore-held"
_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW


@dataclass(slots=True)
class Inventory:
    current_readable: bool
    pending_identities: set[tuple[int, int]] = field(default_factory=set)
    held_in_intake: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    working_upload_rows: int = 0
    working_removal_rows: int = 0
    removal_slots: int = 0
    unsettled_imports: int = 0
    current_unsettled_imports: int = 0
    group_inputs: list[str] = field(default_factory=list)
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


_UNSETTLED = "('queued', 'staging', 'publishing', 'blocked_space')"

# (device, inode, size, mtime_ns): the identity a C2 member was recorded with.
Identity = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class _Unsettled:
    """Unfinished C2 groups: their count, the recorded identity of every member, and
    every intake name a member was recorded at."""

    groups: int
    members: set[Identity]
    intake_names: set[str]


@dataclass(frozen=True, slots=True)
class _Evidence:
    """What the preserved current DB knows that the snapshot may not."""

    journal: set[tuple[int, int]]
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
    names: set[str] = set()
    for dev, ino, size, mtime, current, source in rows:
        members.add((int(dev), int(ino), int(size), int(mtime)))
        for rel in (current, source):
            parts = str(rel).split("/") if rel is not None else []
            if len(parts) == 2 and parts[0] == "incoming":
                names.add(parts[1])
    return _Unsettled(int(groups), members, names)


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
                return _Evidence(_read_journal(db), _unsettled(db))
            finally:
                db.close()
        except OSError, sqlite3.Error:
            return None


def _snapshot_owned(db: sqlite3.Connection) -> set[tuple[str, int, int]]:
    rows = db.execute(
        "SELECT current_relpath, source_dev, source_ino FROM candidate_files"
    ).fetchall()
    return {(str(r[0]), int(r[1]), int(r[2])) for r in rows}


def _partial_intake_groups(
    db: sqlite3.Connection, present: dict[str, os.stat_result]
) -> set[str]:
    """Intake names of snapshot groups that are no longer whole in intake. Without the
    current DB nothing proves where the missing members went, so the rest must not
    come back as a smaller drop."""
    groups: dict[str, list[tuple[str, Identity]]] = {}
    for cid, rel, dev, ino, size, mtime in db.execute(
        "SELECT candidate_id, current_relpath, source_dev, source_ino, size, mtime_ns"
        " FROM candidate_files WHERE current_relpath LIKE 'incoming/%'"
    ):
        ident = (int(dev), int(ino), int(size), int(mtime))
        groups.setdefault(str(cid), []).append((str(rel)[len("incoming/") :], ident))
    partial: set[str] = set()
    for members in groups.values():
        whole = all(
            name in present and _identity(present[name]) == ident
            for name, ident in members
        )
        if not whole:
            partial.update(name for name, _ident in members if name in present)
    return partial


def _identity(st: os.stat_result) -> Identity:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _incoming(mount: VerifiedMount) -> list[tuple[str, os.stat_result]]:
    fd = mount.child_fds["incoming"]
    out = []
    for name in sorted(os.listdir(fd)):
        st = os.lstat(name, dir_fd=fd)
        if stat.S_ISREG(st.st_mode):
            out.append((name, st))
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
    inv.pending_identities = _read_journal(working) | (
        evidence.journal if evidence else set()
    )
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
    members, recorded_names = set(unsettled.members), set(unsettled.intake_names)
    if evidence is not None:
        inv.current_unsettled_imports = evidence.unsettled.groups
        members |= evidence.unsettled.members
        recorded_names |= evidence.unsettled.intake_names
    member_inodes = {(dev, ino) for dev, ino, _size, _mtime in members}
    inv.settled_mismatches = _settled_mismatches(mount, working)
    owned = _snapshot_owned(working)
    intake = _incoming(mount)
    partial = (
        _partial_intake_groups(working, dict(intake)) if evidence is None else set()
    )
    for name, st in intake:
        if (st.st_dev, st.st_ino) in inv.pending_identities:
            inv.held_in_intake.append(name)
        elif _identity(st) in members:
            inv.group_inputs.append(name)
        elif (st.st_dev, st.st_ino) in member_inodes:
            inv.unresolved.append(name)  # an owned inode that changed since
        elif name in recorded_names:
            # Another file at an unfinished member's intake path: a different identity
            # proves neither that the group owns it nor that it is a new drop.
            inv.unresolved.append(name)
        elif evidence is None and (
            (f"incoming/{name}", st.st_dev, st.st_ino) not in owned or name in partial
        ):
            inv.unresolved.append(name)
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


def _move_out_of_intake(mount: VerifiedMount, names: list[str]) -> None:
    private_fd = _open_child(mount.child_fds[".staging"], PRIVATE_DIR, mount.root_dev)
    try:
        held_fd = _open_child(private_fd, HELD_DIR, mount.root_dev)
        try:
            fs = PosixMediaFilesystem()
            incoming_fd = mount.child_fds["incoming"]
            for name in names:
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
                f"pending upload handoffs in intake: {len(inv.held_in_intake)}",
                file=out,
            )
            print(f"unresolved intake entries: {len(inv.unresolved)}", file=out)
            print(f"upload rows to strip: {inv.working_upload_rows}", file=out)
            print(f"removal intents to strip: {inv.working_removal_rows}", file=out)
            print(f"removal slots kept: {inv.removal_slots}", file=out)
            print(f"unfinished imports in backup: {inv.unsettled_imports}", file=out)
            print(
                f"unfinished imports in current: {inv.current_unsettled_imports}",
                file=out,
            )
            print(
                f"unfinished import inputs in intake: {len(inv.group_inputs)}",
                file=out,
            )
            print(
                f"settled files not matching the tree: {inv.settled_mismatches}",
                file=out,
            )
            if inv.unresolved and not args.quarantine_unresolved:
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
                inv.held_in_intake
                + inv.group_inputs
                + (inv.unresolved if args.quarantine_unresolved else [])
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
