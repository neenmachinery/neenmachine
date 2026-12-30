"""Offline DB-only restore of `media.db` for removals and imports (media stopped).

`python -m nm_svc_media.restore_cli --working WORKING.db [--current CURRENT.db]
[--apply] [--quarantine-unresolved] [--retire-unsettled-imports]
[--drop-missing-library-rows]`

`WORKING.db` is a copy of the verified backup snapshot that will be installed;
`CURRENT.db` is the preserved pre-restore database (its `-wal`/`-shm` files are read
from the same directory, on a private copy). Browser uploads need nothing here: a
partial is an inert `.nmpart` dot-file, and only a complete file has a real name.

One evidence model owns every decision (`Evidence`, read the same way from both DBs):
every member of an unfinished C2 group (queued, staging, publishing, blocked on
space) and every member of a removal intent (its typed member rows, read by the live
removal reader) is a `Held` record with its recorded identity, tagged with its
owner. Every recorded identity and path passes the one live validator
(`removals.recorded_identity`, `removals.recorded_relpath` with the tree areas its
column allows) before any lookup: candidate files (current and source paths), import
and plan targets and plan staging paths, and removal members. A row that fails, or a
removal whose member rows are not its one roster (the count and digest frozen at
claim, and the candidate's files while it exists), is an invalid record, never a
lookup: it always exits 2 before any change, and no flag waives it (not
`--drop-missing-library-rows`, not `--quarantine-unresolved`).

- intake (`classify_intake`): the filesystem is read once (inode only, no-follow,
  relative to the verified `incoming` descriptor), then `precedence` decides over the
  one held set. a removal-held inode in intake is unresolved (a removal is never
  replayed and its private bytes are never deleted here). for C2: an entry at a
  recorded path must match every record there, from both DBs, or it is unresolved;
  an exact member anywhere else is a proven input; a member inode that changed is
  unresolved; anything else is an unrelated drop and stays. with no readable current
  DB, every entry the snapshot does not prove whole is unresolved.
- unfinished imports are refused unless `--retire-unsettled-imports`: proven inputs
  leave intake first (to `.staging/.restore-held/`, exclusive rename, bytes kept),
  then the backup's candidates become terminal `conflict`.
- unresolved intake is refused unless `--quarantine-unresolved` moves it to the same
  held directory. that flag resolves intake only.
- settled rows (published imports and placed review groups) are checked against the
  tree with validated paths and the no-follow same-device directory opener. a group
  with no member left at any recorded path (after a completed or interrupted
  removal) is refused unless `--drop-missing-library-rows` deletes its rows (metadata
  only; capture slots and their bytes stay). any other mismatch (a member present
  with another identity, an invalid path) is always refused: resolve it offline.
- `--apply` syncs intake and the held directory on every run, also when nothing is
  left to move, then strips every removal intent and marks the library dirty (one
  Jellyfin rescan). capture slots under `.staging/.web-removals/` are counted, kept.
- the working copy must pass integrity, media schema, and foreign key checks before
  anything moves, and again after `--apply`.

Prints counts only (no paths, names, or identifiers). Exit codes: 0 done and nothing
left; 1 a dry run with actions pending; 2 keep media stopped, this run changed
nothing; 3 error (an apply can stop after moving some files: keep media stopped and
rerun with the same copies).
"""

from __future__ import annotations

import argparse
import errno
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TextIO

from .config import MediaConfig, load_config
from .fs import PosixMediaFilesystem
from .model import ValidationError
from .mount import MountGuard, VerifiedMount
from .removals import PRIVATE_DIR as REMOVAL_DIR
from .removals import (
    SOURCE_AREAS,
    TREE_AREAS,
    MalformedIntent,
    mark_library_dirty,
    member_areas,
    read_intents,
    recorded_identity,
    recorded_relpath,
    settled_area,
)
from .storage import _row_to_file, utc_now

HELD_DIR = ".restore-held"
_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW

# (device, inode, size, mtime_ns): the identity a member was recorded with.
Identity = tuple[int, int, int, int]
# A listed intake entry: its name in the listing and the identity it had there.
Entry = tuple[str, Identity]
# A snapshot group member recorded in intake: its `incoming/` name and identity.
Recorded = tuple[str, Identity]
# A validated settled file: `<parent>/<leaf>/<name>` and its recorded inode.
SettledFile = tuple[str, str, int, int]


# --- evidence: one held set from both DBs -------------------------------------------


@dataclass(frozen=True, slots=True)
class Held:
    """One member a restore must keep out of intake, and what holds it. `intake` is
    the `incoming/` name it was recorded at (C2 only; removals record settled paths)."""

    owner: Literal["c2", "removal"]
    identity: Identity
    intake: str | None = None


@dataclass(slots=True)
class Evidence:
    """What one DB says: its held members, unfinished groups, removal intents, and
    records whose paths, identities, or removal members fail validation."""

    held: list[Held] = field(default_factory=list)
    # settled groups (candidate id -> tree area and `(leaf, name, dev, ino)` files),
    # only those whose every file is valid
    settled: dict[str, tuple[str, list[SettledFile]]] = field(default_factory=dict)
    unfinished_groups: int = 0
    removal_intents: int = 0
    invalid: int = 0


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
_UNSETTLED_STATES = ("queued", "staging", "publishing", "blocked_space")
_UNSETTLED = "(" + ", ".join(f"'{s}'" for s in _UNSETTLED_STATES) + ")"


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _columns(db: sqlite3.Connection, table: str) -> frozenset[str]:
    return frozenset(r[1] for r in db.execute(f"PRAGMA table_info({table})"))


def is_media_db(db: sqlite3.Connection) -> bool:
    """Only a media DB's records are evidence."""
    return all(cols <= _columns(db, t) for t, cols in _BASE_COLUMNS.items())


class _Invalid(Exception):
    """A DB path, identity, or removal intent that fails validation."""


def _path(relpath: object, areas: frozenset[str]) -> list[str]:
    """The one path gate (`removals.recorded_relpath`) as a restore record check:
    every path read from either DB passes it before any lookup or change."""
    try:
        return recorded_relpath(relpath, areas)
    except ValidationError:
        raise _Invalid from None


def _intake_name(relpath: object, areas: frozenset[str]) -> str | None:
    """The `incoming/` name of a recorded path, validated whole first; None for a
    valid path in any other area (never looked up in intake)."""
    parts = _path(relpath, areas)
    if parts[0] != "incoming":
        return None
    if len(parts) != 2:
        raise _Invalid
    return parts[1]


def _library_target(relpath: object) -> None:
    """An import's or plan's target: exactly `Movies/<folder>/<filename>`."""
    if len(_path(relpath, frozenset({"Movies"}))) != 3:
        raise _Invalid


def _identity_of(dev: object, ino: object, size: object, mtime: object) -> Identity:
    """The live removal validator (`removals.recorded_identity`), as a restore record
    check: every identity read from either DB passes it before any lookup."""
    try:
        return recorded_identity(dev, ino, size, mtime)
    except ValidationError:
        raise _Invalid from None


def _settled_place(parent: str, relpath: object) -> tuple[str, str]:
    """`(leaf, name)` of a settled file, which sits at `<parent>/<leaf>/<name>`."""
    parts = _path(relpath, frozenset({parent}))
    if len(parts) != 3:
        raise _Invalid
    return parts[1], parts[2]


def constraint_violations(db: sqlite3.Connection) -> int | None:
    """None when the file is structurally damaged; else how many rows break a CHECK
    constraint. A raw write can bypass the schema's checks, so a structurally sound
    DB with violations is evidence with invalid records (exit 2), not an unreadable
    or damaged copy."""
    db.execute("PRAGMA ignore_check_constraints = ON")
    try:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            return None
    finally:
        db.execute("PRAGMA ignore_check_constraints = OFF")
    rows = db.execute("PRAGMA integrity_check").fetchall()
    return 0 if rows == [("ok",)] else len(rows)


def read_evidence(db: sqlite3.Connection) -> Evidence:
    """Every held member and settled file of one media DB, after checking every
    recorded file.

    Every candidate file row (any state) must have a valid identity and valid paths
    (a settled one also its `<parent>/<leaf>/<name>` place), or it is an invalid
    record and is never looked up. A captured C2 member is renamed into `.staging/`,
    so its identity is the same inode; its intake name stays in `source_relpath`. An
    uncaptured one is still at `current_relpath`. Removal members come from the
    typed member rows, decoded by the live reader (`removals.read_intents`)."""
    ev = Evidence(invalid=constraint_violations(db) or 0)
    invalid_groups: set[str] = set()
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT f.*, c.state AS cand_state, c.location AS cand_location"
            " FROM candidate_files f JOIN candidates c ON c.id = f.candidate_id"
            " ORDER BY c.id"
        ).fetchall()
    finally:
        db.row_factory = None
    for row in rows:
        f = _row_to_file(row)
        cid, state, location = f.candidate_id, row["cand_state"], row["cand_location"]
        parent = settled_area(state, location, f.capture_phase)
        try:
            ident = _identity_of(f.source_dev, f.source_ino, f.size, f.mtime_ns)
            try:
                areas = member_areas(f, state, location)
            except ValidationError:
                raise _Invalid from None
            # `source_relpath` is the only path the schema lets be absent.
            paths = [(f.current_relpath, areas)]
            if f.source_relpath is not None:
                paths.append((f.source_relpath, SOURCE_AREAS))
            names = {n for n in (_intake_name(*p) for p in paths) if n is not None}
            place = (
                None if parent is None else _settled_place(parent, f.current_relpath)
            )
        except _Invalid:
            ev.invalid += 1
            invalid_groups.add(str(cid))
            continue
        if state in _UNSETTLED_STATES:
            ev.held += [Held("c2", ident, n) for n in sorted(names)] or [
                Held("c2", ident)
            ]
        if parent is not None and place is not None:
            files = ev.settled.setdefault(str(cid), (parent, []))[1]
            files.append((*place, ident[0], ident[1]))
    for cid in invalid_groups:
        ev.settled.pop(cid, None)  # a group with an invalid file is never decided
    ev.invalid += _invalid_import_paths(db)
    ev.unfinished_groups = db.execute(
        f"SELECT count(*) FROM candidates WHERE state IN {_UNSETTLED}"
    ).fetchone()[0]
    if not _has_table(db, "media_removals"):
        return ev
    ev.removal_intents = db.execute("SELECT count(*) FROM media_removals").fetchone()[0]
    db.row_factory = sqlite3.Row
    try:
        intents = read_intents(db)  # the live reader: typed members, at least one
    except MalformedIntent, sqlite3.Error:
        ev.invalid += ev.removal_intents  # a malformed intent holds unknown bytes
        return ev
    finally:
        db.row_factory = None
    ev.held += [
        Held("removal", (m.dev, m.ino, m.size, m.mtime_ns))
        for intent in intents
        for m in intent.members
    ]
    return ev


def _invalid_import_paths(db: sqlite3.Connection) -> int:
    """Imports and import plans whose recorded paths fail the path gate: a target
    outside `Movies/<folder>/<filename>` or a plan staging path outside `.staging/`."""
    bad = 0
    for kind, value in db.execute(
        "SELECT 'target', target_relpath FROM imports"
        " UNION ALL SELECT 'target', target_relpath FROM import_plans"
        " UNION ALL SELECT 'staging', staging_relpath FROM import_plans"
    ):
        try:
            if kind == "target":
                _library_target(value)
            else:
                _path(value, frozenset({".staging"}))
        except _Invalid:
            bad += 1
    return bad


def _lossless(db: sqlite3.Connection) -> sqlite3.Connection:
    """Read text without loss: bytes that are not UTF-8 reach the path gate (which
    refuses them as an invalid record) instead of failing the read."""
    db.text_factory = lambda b: b.decode("utf-8", "surrogateescape")
    return db


def _evidence(db: sqlite3.Connection) -> Evidence:
    """`read_evidence` of a readable media DB. A read that fails part way is an
    invalid record (exit 2 with every flag), never absent evidence."""
    try:
        return read_evidence(db)
    except sqlite3.Error:
        return Evidence(invalid=1)


def _read_current(current: Path | None) -> Evidence | None:
    """Evidence of the preserved current DB, read on a private copy (WAL included);
    None if it is unreadable or not a media DB."""
    if current is None or not current.is_file():
        return None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            for suffix in ("", "-wal", "-shm"):
                src = Path(f"{current}{suffix}")
                if src.exists():
                    shutil.copy2(src, Path(tmp) / f"current.db{suffix}")
            db = _lossless(sqlite3.connect(Path(tmp) / "current.db"))
            try:
                # A damaged, empty, or unrelated SQLite file is not evidence.
                if constraint_violations(db) is None or not is_media_db(db):
                    return None
                return _evidence(db)
            finally:
                db.close()
        except OSError, sqlite3.Error:
            return None


def _snapshot_groups(db: sqlite3.Connection) -> list[list[Recorded]]:
    """Every snapshot group's members recorded in intake. A group with an invalid
    intake path is left out, so none of its entries is proven whole."""
    groups: dict[str, list[Recorded]] = {}
    invalid: set[str] = set()
    for cid, rel, dev, ino, size, mtime in db.execute(
        "SELECT candidate_id, current_relpath, source_dev, source_ino, size, mtime_ns"
        " FROM candidate_files"
    ):
        try:
            name = _intake_name(rel, TREE_AREAS)
            ident = _identity_of(dev, ino, size, mtime)
        except _Invalid:
            invalid.add(str(cid))
            continue
        if name is not None:
            groups.setdefault(str(cid), []).append((name, ident))
    return [g for cid, g in groups.items() if cid not in invalid]


# --- intake: filesystem evidence, then pure precedence --------------------------------


def _identity(st: os.stat_result) -> Identity:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


@dataclass(frozen=True, slots=True)
class IntakeView:
    """`incoming/` as read once: every listed regular file, and what each recorded
    name resolves to on this volume (its occupant; None when nothing regular)."""

    listed: dict[str, Identity]
    occupants: dict[str, Identity | None]
    by_inode: dict[tuple[int, int], set[str]]  # listed names per (dev, ino)

    def names_of(self, occupant: Identity | None) -> set[str]:
        """The listed names of an occupant's inode (more than one for hardlinks)."""
        if occupant is None:
            return set()
        return self.by_inode.get(occupant[:2], set())


def read_intake(incoming_fd: int, names: Iterable[str]) -> IntakeView:
    listed: dict[str, Identity] = {}
    by_inode: dict[tuple[int, int], set[str]] = {}
    for name in sorted(os.listdir(incoming_fd)):
        st = os.stat(name, dir_fd=incoming_fd, follow_symlinks=False)
        if stat.S_ISREG(st.st_mode):
            listed[name] = _identity(st)
            by_inode.setdefault(listed[name][:2], set()).add(name)
    occupants: dict[str, Identity | None] = {}
    for name in set(names):
        try:
            st = os.stat(name, dir_fd=incoming_fd, follow_symlinks=False)
        except FileNotFoundError, NotADirectoryError:
            occupants[name] = None
            continue
        occupants[name] = _identity(st) if stat.S_ISREG(st.st_mode) else None
    return IntakeView(listed, occupants, by_inode)


@dataclass(slots=True)
class Intake:
    """Listed `incoming/` entries by class. Anything not listed stays untouched."""

    group_inputs: list[Entry] = field(default_factory=list)  # a proven C2 member
    unresolved: list[Entry] = field(default_factory=list)


def _recorded_paths(view: IntakeView, held: list[Held]) -> tuple[set[str], set[str]]:
    """Entries at recorded C2 paths: (mismatched, proven). An occupant is proven only
    when it has the identity of every record at its path, from both DBs."""
    expected: dict[str, set[Identity]] = {}
    for h in held:
        if h.intake is not None:
            expected.setdefault(h.intake, set()).add(h.identity)
    mismatched: set[str] = set()
    proven: set[str] = set()
    for name, idents in expected.items():
        occupant = view.occupants[name]
        (proven if idents == {occupant} else mismatched).update(view.names_of(occupant))
    return mismatched, proven


def _whole_snapshot_entries(
    view: IntakeView, snapshot_groups: list[list[Recorded]]
) -> set[str]:
    """Entries at paths of snapshot groups whose members all occupy their paths."""
    accepted: set[str] = set()
    for group in snapshot_groups:
        if all(view.occupants[name] == ident for name, ident in group):
            for name, _ident in group:
                accepted |= view.names_of(view.occupants[name])
    return accepted


def precedence(
    view: IntakeView,
    held: list[Held],
    snapshot_groups: list[list[Recorded]] | None,
) -> Intake:
    """Classify every listed entry by inode, never by name, in this order:

    1. a removal-held inode, or an entry occupying a recorded C2 path that differs
       from any identity recorded there (either DB): unresolved;
    2. occupying a recorded path with the identity of every record there, or an exact
       C2 member identity anywhere: a proven input;
    3. a C2 member inode whose size or mtime changed: unresolved;
    4. with no current DB (`snapshot_groups` given), any entry not occupying a path of
       a snapshot group whose members all occupy their recorded paths: unresolved;
    5. else an unrelated drop that stays.
    """
    removal_inodes = {h.identity[:2] for h in held if h.owner == "removal"}
    members = {h.identity for h in held if h.owner == "c2"}
    member_inodes = {ident[:2] for ident in members}
    mismatched, proven = _recorded_paths(view, held)
    accepted = (
        None
        if snapshot_groups is None
        else _whole_snapshot_entries(view, snapshot_groups)
    )
    out = Intake()
    for name, ident in view.listed.items():
        if name in mismatched or ident[:2] in removal_inodes:
            out.unresolved.append((name, ident))
        elif name in proven or ident in members:
            out.group_inputs.append((name, ident))
        elif ident[:2] in member_inodes or (
            accepted is not None and name not in accepted
        ):
            out.unresolved.append((name, ident))
    return out


def classify_intake(
    incoming_fd: int,
    *,
    held: list[Held],
    snapshot_groups: list[list[Recorded]] | None,
) -> Intake:
    names = [h.intake for h in held if h.intake is not None]
    names += [name for group in snapshot_groups or [] for name, _ident in group]
    return precedence(read_intake(incoming_fd, names), held, snapshot_groups)


# --- settled rows against the tree ---------------------------------------------------


@dataclass(slots=True)
class Settled:
    """Settled files that do not match the tree, and the groups with no member left
    at any recorded path (the only ones `--drop-missing-library-rows` may drop). A
    group with an invalid file is not here: it is an invalid record (exit 2)."""

    mismatched_files: int = 0
    missing: set[str] = field(default_factory=set)  # candidate ids
    other_mismatches: int = 0  # mismatched files of groups that are not missing


def _settled_file(mount: VerifiedMount, parent: str, file: SettledFile) -> str:
    """`ok`, `absent` (nothing at the validated place), or `mismatch`."""
    leaf, name, dev, ino = file
    try:
        fd, _st = PosixMediaFilesystem().open_dir_nofollow(
            mount.child_fds[parent], leaf, expected_dev=mount.root_dev
        )
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "mismatch"  # a symlink, not a directory, or another device
    try:
        st = os.lstat(name, dir_fd=fd)
    except FileNotFoundError:
        return "absent"
    finally:
        os.close(fd)
    ok = stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == (dev, ino)
    return "ok" if ok else "mismatch"


def check_settled(
    mount: VerifiedMount, settled: dict[str, tuple[str, list[SettledFile]]]
) -> Settled:
    """Compare the validated settled groups (`Evidence.settled`) with the tree."""
    out = Settled()
    for cid, (parent, files) in sorted(settled.items()):
        results = [_settled_file(mount, parent, f) for f in files]
        bad = sum(r != "ok" for r in results)
        out.mismatched_files += bad
        if all(r == "absent" for r in results):
            out.missing.add(cid)
        else:
            out.other_mismatches += bad
    return out


# --- inventory, report, refusal -----------------------------------------------------


@dataclass(slots=True)
class Inventory:
    current_readable: bool
    intake: Intake
    settled: Settled
    removal_intents: int
    removal_slots: int
    unsettled_imports: int
    current_unsettled_imports: int
    invalid_records: int


def _removal_slots(mount: VerifiedMount) -> int:
    try:
        fd = os.open(REMOVAL_DIR, _O_DIR, dir_fd=mount.child_fds[".staging"])
    except FileNotFoundError:
        return 0
    try:
        return len(os.listdir(fd))
    finally:
        os.close(fd)


def take_inventory(
    mount: VerifiedMount, working: sqlite3.Connection, current: Path | None
) -> Inventory:
    backup = _evidence(working)
    now = _read_current(current)
    held = backup.held + (now.held if now is not None else [])
    return Inventory(
        current_readable=now is not None,
        intake=classify_intake(
            mount.child_fds["incoming"],
            held=held,
            snapshot_groups=_snapshot_groups(working) if now is None else None,
        ),
        settled=check_settled(mount, backup.settled),
        removal_intents=backup.removal_intents,
        removal_slots=_removal_slots(mount),
        unsettled_imports=backup.unfinished_groups,
        current_unsettled_imports=now.unfinished_groups if now is not None else 0,
        invalid_records=backup.invalid + (now.invalid if now is not None else 0),
    )


def _report(inv: Inventory, out: TextIO) -> None:
    readable = "readable" if inv.current_readable else "unreadable"
    for line in (
        f"current journal: {readable}",
        f"invalid records: {inv.invalid_records}",
        f"unresolved intake entries: {len(inv.intake.unresolved)}",
        f"removal intents to strip: {inv.removal_intents}",
        f"removal slots kept: {inv.removal_slots}",
        f"unfinished imports in backup: {inv.unsettled_imports}",
        f"unfinished imports in current: {inv.current_unsettled_imports}",
        f"unfinished import inputs in intake: {len(inv.intake.group_inputs)}",
        f"settled files not matching the tree: {inv.settled.mismatched_files}",
        f"settled groups missing from the tree: {len(inv.settled.missing)}",
    ):
        print(line, file=out)


def _refusal(inv: Inventory, args: argparse.Namespace) -> str | None:
    """Why media must stay stopped with these flags (exit 2), or None."""
    if inv.invalid_records:
        return "the databases hold invalid paths, identities, or removal members"
    if inv.settled.other_mismatches:
        return "settled groups do not match the tree"
    if inv.settled.missing and not args.drop_missing_library_rows:
        return "settled groups are missing from the tree"
    if inv.intake.unresolved and not args.quarantine_unresolved:
        return "intake cannot be classified safely"
    if (
        inv.unsettled_imports or inv.current_unsettled_imports
    ) and not args.retire_unsettled_imports:
        return "there are unfinished imports"
    return None


# --- apply ---------------------------------------------------------------------------


def _open_held(mount: VerifiedMount, *, create: bool) -> int | None:
    """Open the held directory (creating it only when files must move), verify it,
    then sync its parent whether or not this run created it: a rerun after a failed
    parent sync must not trust an entry that may not be durable."""
    staging_fd = mount.child_fds[".staging"]
    if create:
        try:
            os.mkdir(HELD_DIR, 0o700, dir_fd=staging_fd)
        except FileExistsError:
            pass
    try:
        fd = os.open(HELD_DIR, _O_DIR, dir_fd=staging_fd)
    except FileNotFoundError:
        return None
    try:
        if os.fstat(fd).st_dev != mount.root_dev:
            raise OSError(errno.EXDEV, "held directory crossed device")
        os.fsync(staging_fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _quarantine(mount: VerifiedMount, entries: list[Entry]) -> None:
    """Move each listed `incoming/` entry into `.staging/.restore-held/` (same volume,
    exclusive rename, bytes kept), only while the name still has the identity it was
    classified with; a clash gets a numbered name. Intake and the held directory are
    synced on every call, also with nothing to move: an earlier run may have renamed
    a file and failed before its sync."""
    incoming_fd = mount.child_fds["incoming"]
    held_fd = _open_held(mount, create=bool(entries))
    try:
        fs = PosixMediaFilesystem()
        for name, ident in entries:
            assert held_fd is not None
            st = os.stat(name, dir_fd=incoming_fd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode) or _identity(st) != ident:
                raise OSError("entry changed since it was classified")
            for n in range(1000):
                target = name if n == 0 else f"{n}-{name}"
                try:
                    fs.rename_exclusive(incoming_fd, name, held_fd, target)
                    break
                except FileExistsError:
                    continue
            else:
                raise OSError("no free name in the held directory")
        os.fsync(incoming_fd)
        if held_fd is not None:
            os.fsync(held_fd)
    finally:
        if held_fd is not None:
            os.close(held_fd)


def _rewrite(working: sqlite3.Connection, missing: set[str]) -> None:
    """One transaction: retire unfinished imports (terminal conflict, so no C2 pass
    replays them), strip every removal intent, drop the missing settled groups'
    rows (the import first: it cascades deliveries and links; the candidate cascades
    its files and plan), and mark the library dirty."""
    now = utc_now()
    with working:
        working.execute(
            "UPDATE candidates SET state = 'conflict',"
            " review_reason = 'source_changed', version = version + 1,"
            f" updated_at = ? WHERE state IN {_UNSETTLED}",
            (now,),
        )
        if _has_table(working, "media_removals"):
            working.execute("DELETE FROM media_removals")
        for cid in sorted(missing):
            working.execute("DELETE FROM imports WHERE candidate_id = ?", (cid,))
            working.execute("DELETE FROM candidates WHERE id = ?", (cid,))
        if _has_table(working, "library_dirty"):
            mark_library_dirty(working, now)


def _working_problem(working: sqlite3.Connection) -> str | None:
    try:
        if constraint_violations(working) is None:
            return "integrity check failed"
        if not is_media_db(working):
            return "is not a media database"
        if working.execute("PRAGMA foreign_key_check").fetchall():
            return "foreign key check failed"
    except sqlite3.Error:
        return "is unreadable"
    return None


def _parse(argv: list[str]) -> argparse.Namespace | None:
    parser = argparse.ArgumentParser(prog="restore_cli", add_help=False)
    parser.add_argument("--working", type=Path, required=True)
    parser.add_argument("--current", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--quarantine-unresolved", action="store_true")
    parser.add_argument("--retire-unsettled-imports", action="store_true")
    parser.add_argument("--drop-missing-library-rows", action="store_true")
    try:
        return parser.parse_args(argv)
    except SystemExit:
        return None


def run_cli(
    argv: list[str],
    *,
    config_loader: Callable[[], MediaConfig] = load_config,
    guard_factory: Callable[[MediaConfig], MountGuard] = MountGuard,
    stdout: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    args = _parse(argv)
    if args is None:
        return 3
    if not args.working.is_file():
        print("error: working copy missing", file=out)
        return 3
    result, mount = guard_factory(config_loader()).open_verified()
    if not result.ok or mount is None:
        print(f"error: media root not verified ({result.reason})", file=out)
        return 3
    working = _lossless(sqlite3.connect(args.working))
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
            _report(inv, out)
            refusal = _refusal(inv, args)
            if refusal is not None:
                print(f"keep media stopped: {refusal}", file=out)
                return 2
            # Inputs of unfinished groups leave intake before their authority is
            # retired, so no part of a group can come back as a new drop.
            to_move = inv.intake.group_inputs + inv.intake.unresolved
            if not args.apply:
                pending = (
                    to_move
                    or inv.removal_intents
                    or inv.unsettled_imports
                    or inv.current_unsettled_imports
                    or inv.settled.missing
                )
                return 1 if pending else 0
            _quarantine(mount, to_move)
        _rewrite(working, inv.settled.missing)
        problem = _working_problem(working)
        if problem is not None:
            print(f"error: working copy {problem}", file=out)
            return 3
        print(f"moved out of intake: {len(to_move)}", file=out)
        print(f"unfinished imports retired: {inv.unsettled_imports}", file=out)
        print(f"missing settled groups dropped: {len(inv.settled.missing)}", file=out)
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
