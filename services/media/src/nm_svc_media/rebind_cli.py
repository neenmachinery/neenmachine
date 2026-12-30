"""Offline identity rebind after a verified media drive move (run with media stopped).

`python -m nm_svc_media.rebind_cli --database MEDIA.db [--source-root PATH
--source-volume-uuid UUID | --trust-recorded-hashes] [--apply]`

A stopped `rsync -a` copy keeps relative paths and bytes but gives every file a new
device and inode, so the recorded identities of settled groups (published imports
and placed review groups) no longer match: C3, review verification and removal would
all refuse them. This step proves each copy and records the destination identities:

- the configured root is the destination; `--source-root` with its volume UUID is
  the old drive. Each source group must match the DB exactly (names, single-link
  regular files, recorded identity and SHA-256); each destination group must have
  exactly the same names, sizes and recorded SHA-256 (streamed, no-follow dirfds).
- without the old tree, `--trust-recorded-hashes` binds a destination group against
  its recorded manifest and every member's recorded SHA-256 only.
- `--apply` updates the members' device/inode/mtime in one transaction with a
  version compare-and-set per group, bumps each version and drops cached links.

Refuses while any upload, removal or C2 work is unsettled. Prints counts only.
Exit 0 done/nothing to do, 1 dry run with rebinds pending, 2 refused or unresolved
(keep media stopped), 3 error.
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import sqlite3
import stat
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TextIO

from nm_core.db import transaction

from . import storage
from .config import MediaConfig, load_config
from .fs import PosixMediaFilesystem
from .model import NotFoundError
from .mount import MountGuard, VerifiedMount
from .removals import Member, Source, removable

_UNSETTLED_SQL = (
    "SELECT (SELECT count(*) FROM web_uploads WHERE phase != 'complete')"
    " + (SELECT count(*) FROM media_removals)"
    " + (SELECT count(*) FROM candidates"
    "    WHERE state IN ('queued', 'staging', 'publishing', 'blocked_space'))"
)


@dataclass(frozen=True, slots=True)
class Rebind:
    candidate_id: str
    version: int
    import_id: str | None
    parent: str
    leaf: str
    identities: tuple[tuple[str, int, int, int], ...]  # (name, dev, ino, mtime_ns)


def _identity(fd: int, m: Member) -> os.stat_result | None:
    try:
        st = os.lstat(m.name, dir_fd=fd)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != m.size:
        return None
    return st


def _open(mount: VerifiedMount, source: Source) -> int | None:
    try:
        fd, _st = PosixMediaFilesystem().open_dir_nofollow(
            mount.child_fds[source.parent], source.leaf, expected_dev=mount.root_dev
        )
    except OSError:
        return None
    return fd


def _bound(fd: int, members: tuple[Member, ...]) -> bool:
    for m in members:
        st = _identity(fd, m)
        if st is None or (st.st_dev, st.st_ino, st.st_mtime_ns) != (
            m.dev,
            m.ino,
            m.mtime_ns,
        ):
            return False
    return True


def _verified(fd: int, members: tuple[Member, ...], *, recorded: bool) -> list | None:
    """Exact names and streamed SHA-256; `recorded` also requires the recorded identity."""
    fs = PosixMediaFilesystem()
    if fs.list_dir(fd) != sorted(m.name for m in members):
        return None
    found = []
    for m in members:
        st = _identity(fd, m)
        if st is None:
            return None
        if recorded and (st.st_dev, st.st_ino, st.st_mtime_ns) != (
            m.dev,
            m.ino,
            m.mtime_ns,
        ):
            return None
        ok, _reason = fs.verify_regular_file(
            fd,
            m.name,
            expected_dev=st.st_dev,
            expected_ino=st.st_ino,
            expected_size=m.size,
            expected_mtime_ns=st.st_mtime_ns,
            expected_sha256=m.sha256,
        )
        if not ok:
            return None
        found.append((m.name, st.st_dev, st.st_ino, st.st_mtime_ns))
    return found


def plan_rebinds(
    db: sqlite3.Connection,
    database: Path,
    dest: VerifiedMount,
    source: VerifiedMount | None,
) -> tuple[list[Rebind], int, int]:
    """Return `(rebinds, already_bound, unresolved)` over every settled group."""
    ids = [
        r[0]
        for r in db.execute(
            "SELECT id FROM candidates WHERE (state = 'imported' AND location = 'movies')"
            " OR (state = 'review' AND location = 'review') ORDER BY id"
        ).fetchall()
    ]
    rebinds: list[Rebind] = []
    bound = unresolved = 0
    for cid in ids:
        try:
            detail = storage.get_candidate_detail(cid, database=database)
        except NotFoundError:
            continue
        group = removable(detail)
        if group is None:
            unresolved += 1  # no provable manifest: never rebind
            continue
        dest_fd = _open(dest, group)
        if dest_fd is None:
            unresolved += 1
            continue
        try:
            if _bound(dest_fd, group.members):
                bound += 1
                continue
            if source is not None:
                src_fd = _open(source, group)
                if src_fd is None:
                    unresolved += 1
                    continue
                try:
                    if _verified(src_fd, group.members, recorded=True) is None:
                        unresolved += 1
                        continue
                finally:
                    os.close(src_fd)
            found = _verified(dest_fd, group.members, recorded=False)
        finally:
            os.close(dest_fd)
        if found is None:
            unresolved += 1
            continue
        rebinds.append(
            Rebind(
                candidate_id=cid,
                version=detail.candidate.version,
                import_id=(detail.import_record.id if detail.import_record else None),
                parent=group.parent,
                leaf=group.leaf,
                identities=tuple(found),
            )
        )
    return rebinds, bound, unresolved


def apply_rebinds(db: sqlite3.Connection, rebinds: list[Rebind], now: str) -> None:
    """One transaction: CAS each group's version, record destination identities."""
    with transaction(db, write=True):
        for rb in rebinds:
            cur = db.execute(
                "UPDATE candidates SET version = version + 1, updated_at = ?"
                " WHERE id = ? AND version = ?",
                (now, rb.candidate_id, rb.version),
            )
            if cur.rowcount != 1:
                raise sqlite3.IntegrityError("version changed")
            for name, dev, ino, mtime_ns in rb.identities:
                cur = db.execute(
                    "UPDATE candidate_files SET source_dev = ?, source_ino = ?,"
                    " mtime_ns = ? WHERE candidate_id = ? AND current_relpath = ?",
                    (
                        dev,
                        ino,
                        mtime_ns,
                        rb.candidate_id,
                        f"{rb.parent}/{rb.leaf}/{name}",
                    ),
                )
                if cur.rowcount != 1:
                    raise sqlite3.IntegrityError("member changed")
            if rb.import_id is not None:
                db.execute(
                    "DELETE FROM media_links WHERE import_id = ?", (rb.import_id,)
                )


def run_cli(
    argv: list[str],
    *,
    config_loader: Callable[[], MediaConfig] = load_config,
    guard_factory: Callable[[MediaConfig], MountGuard] = MountGuard,
    stdout: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    parser = argparse.ArgumentParser(prog="rebind_cli", add_help=False)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--source-root")
    parser.add_argument("--source-volume-uuid")
    parser.add_argument("--trust-recorded-hashes", action="store_true")
    parser.add_argument("--apply", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 3
    if (args.source_root is None) != (args.source_volume_uuid is None) or (
        args.source_root is None
    ) != bool(args.trust_recorded_hashes):
        print(
            "error: give --source-root with --source-volume-uuid,"
            " or --trust-recorded-hashes",
            file=out,
        )
        return 3
    if not args.database.is_file():
        print("error: database missing", file=out)
        return 3
    cfg = config_loader()
    result, dest = guard_factory(cfg).open_verified()
    if not result.ok or dest is None:
        print(f"error: media root not verified ({result.reason})", file=out)
        return 3
    source = None
    with dest:
        if args.source_root is not None:
            src_cfg = dataclasses.replace(
                cfg,
                root=PurePosixPath(args.source_root),
                volume_uuid=args.source_volume_uuid,
            )
            src_result, source = guard_factory(src_cfg).open_verified()
            if not src_result.ok or source is None:
                print(
                    f"error: source root not verified ({src_result.reason})", file=out
                )
                return 3
        try:
            with closing(storage._open_db(args.database)) as db:
                if db.execute(_UNSETTLED_SQL).fetchone()[0]:
                    print(
                        "keep media stopped: settle uploads, removals and imports"
                        " before a drive move",
                        file=out,
                    )
                    return 2
                rebinds, bound, unresolved = plan_rebinds(
                    db, args.database, dest, source
                )
                print(f"already bound: {bound}", file=out)
                print(f"verified copies to rebind: {len(rebinds)}", file=out)
                print(f"unresolved groups: {unresolved}", file=out)
                if unresolved:
                    print(
                        "keep media stopped: some groups could not be proven", file=out
                    )
                    return 2
                if not args.apply:
                    return 1 if rebinds else 0
                apply_rebinds(db, rebinds, storage.utc_now())
                print(f"rebound: {len(rebinds)}", file=out)
                return 0
        except (OSError, sqlite3.Error) as exc:
            print(f"error: {type(exc).__name__}", file=out)
            return 3
        finally:
            if source is not None:
                source.close()


def main() -> int:
    return run_cli(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
