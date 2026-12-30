"""Offline upload part of the media DB-only restore (run with media stopped).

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
from pathlib import Path
from typing import TextIO

from .config import MediaConfig, load_config
from .fs import PosixMediaFilesystem
from .mount import MountGuard, VerifiedMount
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


@dataclass(slots=True)
class Inventory:
    current_readable: bool
    pending_identities: set[tuple[int, int]] = field(default_factory=set)
    tombstones: set[Tombstone] = field(default_factory=set)
    current_tombstones: set[Tombstone] = field(default_factory=set)
    held_in_intake: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    working_upload_rows: int = 0


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


_BASE_COLUMNS: dict[str, frozenset[str]] = {
    "candidates": frozenset({"id", "state", "first_seen_at", "version"}),
    "candidate_files": frozenset(
        {"candidate_id", "kind", "current_relpath", "source_dev", "source_ino"}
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


def _read_current(
    current: Path | None,
) -> tuple[set[tuple[int, int]], set[Tombstone]] | None:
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
                return _read_journal(db), _read_tombstones(db)
            finally:
                db.close()
        except OSError, sqlite3.Error:
            return None


def _snapshot_owned(db: sqlite3.Connection) -> set[tuple[str, int, int]]:
    rows = db.execute(
        "SELECT current_relpath, source_dev, source_ino FROM candidate_files"
    ).fetchall()
    return {(str(r[0]), int(r[1]), int(r[2])) for r in rows}


def _incoming(mount: VerifiedMount) -> list[tuple[str, os.stat_result]]:
    fd = mount.child_fds["incoming"]
    out = []
    for name in sorted(os.listdir(fd)):
        st = os.lstat(name, dir_fd=fd)
        if stat.S_ISREG(st.st_mode):
            out.append((name, st))
    return out


def take_inventory(
    mount: VerifiedMount, working: sqlite3.Connection, current: Path | None
) -> Inventory:
    read = _read_current(current)
    current_ids, current_tombs = read if read is not None else (None, set())
    inv = Inventory(current_readable=read is not None)
    inv.pending_identities = _read_journal(working) | (current_ids or set())
    inv.current_tombstones = current_tombs
    inv.tombstones = _read_tombstones(working) | current_tombs
    exact = {t[:4] for t in inv.tombstones}
    if _has_table(working, "web_uploads"):
        inv.working_upload_rows = working.execute(
            "SELECT count(*) FROM web_uploads"
        ).fetchone()[0]
    owned = _snapshot_owned(working)
    for name, st in _incoming(mount):
        if (st.st_dev, st.st_ino) in inv.pending_identities or (
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
        ) in exact:
            inv.held_in_intake.append(name)
        elif (
            current_ids is None
            and (f"incoming/{name}", st.st_dev, st.st_ino) not in owned
        ):
            inv.unresolved.append(name)
    return inv


def _move_out_of_intake(mount: VerifiedMount, names: list[str]) -> None:
    staging_fd = mount.child_fds[".staging"]
    try:
        os.mkdir(PRIVATE_DIR, 0o700, dir_fd=staging_fd)
        os.fsync(staging_fd)
    except FileExistsError:
        pass
    private_fd = os.open(PRIVATE_DIR, _O_DIR, dir_fd=staging_fd)
    try:
        try:
            os.mkdir(HELD_DIR, 0o700, dir_fd=private_fd)
            os.fsync(private_fd)
        except FileExistsError:
            pass
        held_fd = os.open(HELD_DIR, _O_DIR, dir_fd=private_fd)
        try:
            if os.fstat(held_fd).st_dev != mount.root_dev:
                raise OSError("held directory crossed device")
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
            print(f"aborted upload partials kept: {len(inv.tombstones)}", file=out)
            if inv.unresolved and not args.quarantine_unresolved:
                print(
                    "keep media stopped: intake cannot be classified safely", file=out
                )
                return 2
            to_move = inv.held_in_intake + (
                inv.unresolved if args.quarantine_unresolved else []
            )
            if not args.apply:
                pending = bool(to_move or inv.working_upload_rows)
                return 1 if pending else 0
            _move_out_of_intake(mount, to_move)
        with working:
            for table in ("web_uploads", "media_links"):
                if _has_table(working, table):
                    working.execute(f"DELETE FROM {table}")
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
