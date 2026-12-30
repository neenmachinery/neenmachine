"""Single-owner C2 staged same-volume move and crash-recovery state machine.

C2 executes already-durable C1 import plans (`Movies/Title (Year)`) and review
placement plans (`review/<candidate-id>`) using one unified protocol:
1. Revalidate verified mount identity (`MountGuard`) and `free >= reserve` before
   every filesystem transition.
2. Capture every planned member exclusively via atomic same-volume rename into an
   importer-owned unique `.staging/<candidate-id>[.review]/ready/` directory,
   persisting durable per-member progress in SQLite.
3. Verify complete group membership, regular files, stat identity, and streamed
   SHA-256 before and after exclusive no-overwrite directory publication.
4. Remove only verified empty importer-owned `.staging/` directories after target
   verification; never unlink `incoming/`, `review/`, or `Movies/` paths.
5. Converge deterministically from any crash boundary on restart without data
   loss, duplicate targets, or overwrite/copy/EXDEV fallback.
"""

from __future__ import annotations

import logging
import os
import posixpath
import stat
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import storage
from .config import MediaConfig, evaluate_capacity
from .discovery import Holds, stat_regular_file
from .fs import MediaFilesystem, PosixMediaFilesystem
from .model import (
    MAX_FILENAME_BYTES,
    REVIEW_REASONS,
    CandidateFileRecord,
    CandidateRecord,
    ImportPlanRecord,
    ValidationError,
    import_staging_relpath,
    is_owned_staging_dir_name,
    is_safe_library_component,
    review_staging_relpath,
    review_target_relpath,
    validate_basename,
)
from .mount import MountGuard, VerifiedMount

logger = logging.getLogger("nm_core.media")

MountGuardFactory = Callable[[MediaConfig], MountGuard]
TransitionHook = Callable[[str, str, str | None], None]

PlanKind = Literal["import", "review"]
SourceKind = Literal["incoming", "review"]
PlanOutcome = Literal[
    "imported", "review_placed", "blocked_space", "conflict", "mount_blocked"
]
TargetStatus = Literal["absent", "exact_dir", "collision"]

_READY_SUBDIR = "ready"
_SOURCE_SUBDIR = "source"


@dataclass(frozen=True, slots=True)
class C2Summary:
    """Metadata-only summary of one C2 execution/recovery pass."""

    imported: int = 0
    review_placed: int = 0
    blocked_space: int = 0
    conflicts: int = 0
    mount_blocked: bool = False
    mount_reason: str | None = None


@dataclass(frozen=True, slots=True)
class _ExecutionPlan:
    kind: PlanKind
    source_kind: SourceKind
    candidate_id: str
    staging_dir_name: str
    staging_relpath: str
    target_parent_key: Literal["Movies", "review"]
    target_dir_name: str
    target_dir_relpath: str
    final_location: Literal["movies", "review"]
    members: tuple[CandidateFileRecord, ...]


@dataclass(frozen=True, slots=True)
class _StagingState:
    outer_exists: bool
    source_exists: bool
    source_entries: tuple[str, ...]
    ready_exists: bool
    ready_entries: tuple[str, ...]
    unexpected: bool


def _emit(
    on_transition: TransitionHook | None,
    stage: str,
    candidate_id: str,
    detail: str | None = None,
) -> None:
    if on_transition is not None:
        on_transition(stage, candidate_id, detail)


def _source_entry(
    member: CandidateFileRecord,
    candidate_id: str,
) -> tuple[SourceKind, str] | None:
    if member.source_relpath is None:
        return None
    parts = member.source_relpath.split("/")
    if len(parts) == 2 and parts[0] == "incoming":
        source_kind: SourceKind = "incoming"
        raw_name = parts[1]
    elif len(parts) == 3 and parts[0] == "review" and parts[1] == candidate_id:
        source_kind = "review"
        raw_name = parts[2]
    else:
        return None
    try:
        clean = validate_basename(raw_name)
    except ValidationError:
        return None
    return (source_kind, clean) if clean is not None else None


def _source_basename(member: CandidateFileRecord) -> str | None:
    entry = _source_entry(member, member.candidate_id)
    return None if entry is None else entry[1]


def _is_safe_review_dest(name: str) -> bool:
    try:
        validated = validate_basename(name)
    except ValidationError:
        return False
    if validated is None or validated.startswith("."):
        return False
    return len(validated.encode("utf-8")) <= MAX_FILENAME_BYTES


def _validate_plan_members(
    cand: CandidateRecord,
) -> tuple[tuple[CandidateFileRecord, ...] | None, SourceKind | None, str | None]:
    if not cand.files:
        return None, None, "move_failed"
    ordered = tuple(
        sorted(cand.files, key=lambda m: m.source_relpath or m.current_relpath)
    )
    source_kind: SourceKind | None = None
    seen_dests: set[str] = set()
    for m in ordered:
        entry = _source_entry(m, cand.id)
        if entry is None or m.dest_basename is None or m.sha256 is None:
            return None, None, "move_failed"
        member_source_kind, _src_name = entry
        if source_kind is None:
            source_kind = member_source_kind
        elif source_kind != member_source_kind:
            return None, None, "move_failed"
        dest_key = m.dest_basename.casefold()
        if dest_key in seen_dests:
            return None, None, "name_collision"
        seen_dests.add(dest_key)
    return ordered, source_kind, None


def _build_import_execution_plan(
    cand: CandidateRecord,
    import_plan: ImportPlanRecord,
    ordered: tuple[CandidateFileRecord, ...],
    source_kind: SourceKind,
) -> tuple[_ExecutionPlan | None, str | None]:
    expected_staging = import_staging_relpath(cand.id)
    if import_plan.staging_relpath != expected_staging:
        return None, "move_failed"
    staging_dir_name = cand.id
    if not is_owned_staging_dir_name(staging_dir_name):
        return None, "move_failed"
    parts = import_plan.target_relpath.split("/")
    if len(parts) != 3 or parts[0] != "Movies":
        return None, "name_collision"
    folder_name, video_dest = parts[1], parts[2]
    if not is_safe_library_component(folder_name):
        return None, "name_collision"
    if any(
        m.dest_basename is None or not is_safe_library_component(m.dest_basename)
        for m in ordered
    ):
        return None, "name_collision"
    if sum(1 for m in ordered if m.dest_basename == video_dest) != 1:
        return None, "name_collision"
    return (
        _ExecutionPlan(
            kind="import",
            source_kind=source_kind,
            candidate_id=cand.id,
            staging_dir_name=staging_dir_name,
            staging_relpath=expected_staging,
            target_parent_key="Movies",
            target_dir_name=folder_name,
            target_dir_relpath=f"Movies/{folder_name}",
            final_location="movies",
            members=ordered,
        ),
        None,
    )


def _build_review_execution_plan(
    cand: CandidateRecord,
    ordered: tuple[CandidateFileRecord, ...],
    source_kind: SourceKind,
) -> tuple[_ExecutionPlan | None, str | None]:
    if source_kind != "incoming" or cand.review_reason not in REVIEW_REASONS:
        return None, "move_failed"
    if any(
        m.dest_basename is None or not _is_safe_review_dest(m.dest_basename)
        for m in ordered
    ):
        return None, "name_collision"
    staging_dir_name = f"{cand.id}.review"
    if not is_owned_staging_dir_name(staging_dir_name):
        return None, "move_failed"
    return (
        _ExecutionPlan(
            kind="review",
            source_kind="incoming",
            candidate_id=cand.id,
            staging_dir_name=staging_dir_name,
            staging_relpath=review_staging_relpath(cand.id),
            target_parent_key="review",
            target_dir_name=cand.id,
            target_dir_relpath=review_target_relpath(cand.id),
            final_location="review",
            members=ordered,
        ),
        None,
    )


def _build_execution_plan(
    cand: CandidateRecord,
    import_plan: ImportPlanRecord | None,
) -> tuple[_ExecutionPlan | None, str | None]:
    """Validate and derive the immutable C2 execution plan from durable SQLite rows."""
    ordered, source_kind, err = _validate_plan_members(cand)
    if ordered is None or source_kind is None:
        return None, err or "move_failed"
    if import_plan is not None:
        return _build_import_execution_plan(cand, import_plan, ordered, source_kind)
    return _build_review_execution_plan(cand, ordered, source_kind)


def _open_verified_for_transition(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    *,
    require_capacity: bool,
) -> tuple[VerifiedMount | None, str | None]:
    """Revalidate verified mount identity and optionally require `free >= reserve`."""
    result, mount = mount_guard_factory(cfg).open_verified()
    if not result.ok or mount is None:
        if mount is not None:
            mount.close()
        return None, result.reason or "mount_blocked"
    if require_capacity:
        capacity = evaluate_capacity(
            mount.free_bytes, cfg.reserve_bytes, cfg.warning_bytes
        )
        if capacity.state not in ("ready", "warning"):
            mount.close()
            return None, "space_reserve"
    return mount, None


def _find_target_status(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    plan: _ExecutionPlan,
) -> TargetStatus:
    """Check whether target dir is absent, exact verified directory, or colliding."""
    parent_fd = mount.child_fds[plan.target_parent_key]
    try:
        st = fs.lstat_entry(parent_fd, plan.target_dir_name)
    except OSError:
        return "collision"

    if st is not None:
        if (
            stat.S_ISLNK(st.st_mode)
            or not stat.S_ISDIR(st.st_mode)
            or st.st_dev != mount.root_dev
        ):
            return "collision"
        return "exact_dir"

    # Case-insensitive collision guard across filesystems (Linux ext4 + macOS APFS parity).
    target_fold = plan.target_dir_name.casefold()
    try:
        existing_names = fs.list_dir(parent_fd)
    except OSError:
        return "collision"
    if any(name.casefold() == target_fold for name in existing_names):
        return "collision"
    return "absent"


def _unexpected_staging() -> _StagingState:
    return _StagingState(
        outer_exists=True,
        source_exists=False,
        source_entries=(),
        ready_exists=False,
        ready_entries=(),
        unexpected=True,
    )


def _inspect_staging_subdir(
    fs: MediaFilesystem,
    outer_fd: int,
    sub_name: str,
    *,
    expected_dev: int,
    allowed_entries: set[str],
) -> tuple[bool, tuple[str, ...]]:
    st = fs.lstat_entry(outer_fd, sub_name)
    if (
        st is None
        or stat.S_ISLNK(st.st_mode)
        or not stat.S_ISDIR(st.st_mode)
        or st.st_dev != expected_dev
    ):
        return False, ()
    try:
        sub_fd, _ = fs.open_dir_nofollow(outer_fd, sub_name, expected_dev=expected_dev)
    except OSError:
        return False, ()
    try:
        entries = tuple(fs.list_dir(sub_fd))
    except OSError:
        return False, ()
    finally:
        os.close(sub_fd)
    if any(name not in allowed_entries for name in entries):
        return False, entries
    return True, entries


def _inspect_staging(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    plan: _ExecutionPlan,
) -> _StagingState:
    """Inspect `.staging/<id>[.review]` and its owned children without following links."""
    staging_root_fd = mount.child_fds[".staging"]
    try:
        outer_st = fs.lstat_entry(staging_root_fd, plan.staging_dir_name)
    except OSError:
        return _unexpected_staging()
    if outer_st is None:
        return _StagingState(
            outer_exists=False,
            source_exists=False,
            source_entries=(),
            ready_exists=False,
            ready_entries=(),
            unexpected=False,
        )
    if (
        stat.S_ISLNK(outer_st.st_mode)
        or not stat.S_ISDIR(outer_st.st_mode)
        or outer_st.st_dev != mount.root_dev
    ):
        return _unexpected_staging()

    try:
        outer_fd, _ = fs.open_dir_nofollow(
            staging_root_fd, plan.staging_dir_name, expected_dev=mount.root_dev
        )
    except OSError:
        return _unexpected_staging()

    allowed_outer = (
        {_READY_SUBDIR, _SOURCE_SUBDIR}
        if plan.source_kind == "review"
        else {_READY_SUBDIR}
    )
    try:
        outer_entries = fs.list_dir(outer_fd)
        if any(entry not in allowed_outer for entry in outer_entries):
            return _unexpected_staging()

        source_exists = _SOURCE_SUBDIR in outer_entries
        source_entries: tuple[str, ...] = ()
        if source_exists:
            allowed_src = {
                name for m in plan.members if (name := _source_basename(m)) is not None
            }
            ok_src, source_entries = _inspect_staging_subdir(
                fs,
                outer_fd,
                _SOURCE_SUBDIR,
                expected_dev=mount.root_dev,
                allowed_entries=allowed_src,
            )
            if not ok_src:
                return _unexpected_staging()

        ready_exists = _READY_SUBDIR in outer_entries
        ready_entries: tuple[str, ...] = ()
        if ready_exists:
            allowed_dest = {
                m.dest_basename for m in plan.members if m.dest_basename is not None
            }
            ok_ready, ready_entries = _inspect_staging_subdir(
                fs,
                outer_fd,
                _READY_SUBDIR,
                expected_dev=mount.root_dev,
                allowed_entries=allowed_dest,
            )
            if not ok_ready:
                return _unexpected_staging()
    except OSError:
        return _unexpected_staging()
    finally:
        os.close(outer_fd)

    return _StagingState(
        outer_exists=True,
        source_exists=source_exists,
        source_entries=source_entries,
        ready_exists=ready_exists,
        ready_entries=ready_entries,
        unexpected=False,
    )


def _verify_dir_matches_plan(
    fs: MediaFilesystem,
    parent_fd: int,
    dir_name: str,
    *,
    expected_dev: int,
    plan: _ExecutionPlan,
) -> bool:
    """Verify a directory contains the exact planned filenames, regular files, stats, and SHA-256."""
    try:
        dir_fd, _ = fs.open_dir_nofollow(parent_fd, dir_name, expected_dev=expected_dev)
    except OSError:
        return False
    try:
        entries = fs.list_dir(dir_fd)
        expected_names = sorted(
            m.dest_basename for m in plan.members if m.dest_basename is not None
        )
        if entries != expected_names:
            return False
        for m in plan.members:
            assert m.dest_basename is not None
            assert m.sha256 is not None
            ok, _reason = fs.verify_regular_file(
                dir_fd,
                m.dest_basename,
                expected_dev=m.source_dev,
                expected_ino=m.source_ino,
                expected_size=m.size,
                expected_mtime_ns=m.mtime_ns,
                expected_sha256=m.sha256,
            )
            if not ok:
                return False
        return True
    except OSError:
        return False
    finally:
        os.close(dir_fd)


def _verify_staging_ready_matches_plan(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    plan: _ExecutionPlan,
) -> bool:
    """Verify `.staging/<id>[.review]` contains only `ready/` matching the exact full plan."""
    staging_root_fd = mount.child_fds[".staging"]
    try:
        outer_fd, _ = fs.open_dir_nofollow(
            staging_root_fd, plan.staging_dir_name, expected_dev=mount.root_dev
        )
    except OSError:
        return False
    try:
        if fs.list_dir(outer_fd) != [_READY_SUBDIR]:
            return False
        return _verify_dir_matches_plan(
            fs,
            outer_fd,
            _READY_SUBDIR,
            expected_dev=mount.root_dev,
            plan=plan,
        )
    except OSError:
        return False
    finally:
        os.close(outer_fd)


def _any_planned_inode_in_source(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    plan: _ExecutionPlan,
) -> bool:
    if plan.source_kind == "review":
        try:
            return (
                fs.lstat_entry(mount.child_fds["review"], plan.candidate_id) is not None
            )
        except OSError:
            return True
    incoming_fd = mount.child_fds["incoming"]
    for m in plan.members:
        src_name = _source_basename(m)
        if src_name is None:
            continue
        st = stat_regular_file(incoming_fd, src_name, expected_dev=mount.root_dev)
        if st is not None and (st.st_dev, st.st_ino) == (m.source_dev, m.source_ino):
            return True
    return False


def _cleanup_empty_owned_staging(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    plan: _ExecutionPlan,
    *,
    allow_empty_ready: bool,
) -> Literal["removed", "not_empty", "mount_blocked"]:
    """Remove a strictly empty importer-owned staging directory after revalidating MountGuard."""
    mount, err = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=False
    )
    if mount is None:
        del err
        return "mount_blocked"
    with mount:
        staging_root_fd = mount.child_fds[".staging"]
        try:
            outer_st = fs.lstat_entry(staging_root_fd, plan.staging_dir_name)
        except OSError:
            return "not_empty"
        if outer_st is None:
            return "removed"
        if (
            stat.S_ISLNK(outer_st.st_mode)
            or not stat.S_ISDIR(outer_st.st_mode)
            or outer_st.st_dev != mount.root_dev
        ):
            return "not_empty"

        try:
            outer_fd, _ = fs.open_dir_nofollow(
                staging_root_fd, plan.staging_dir_name, expected_dev=mount.root_dev
            )
        except OSError:
            return "not_empty"
        try:
            entries = fs.list_dir(outer_fd)
            if entries == [_READY_SUBDIR] and allow_empty_ready:
                ready_fd, _ = fs.open_dir_nofollow(
                    outer_fd, _READY_SUBDIR, expected_dev=mount.root_dev
                )
                try:
                    ready_entries = fs.list_dir(ready_fd)
                finally:
                    os.close(ready_fd)
                if ready_entries:
                    return "not_empty"
            elif entries:
                return "not_empty"
        except OSError:
            return "not_empty"
        finally:
            os.close(outer_fd)

        if entries == [_READY_SUBDIR]:
            try:
                fs.rmdir_owned_staging(
                    mount, plan.staging_dir_name, sub_name=_READY_SUBDIR
                )
            except OSError:
                return "not_empty"

        try:
            fs.rmdir_owned_staging(mount, plan.staging_dir_name)
        except OSError:
            return "not_empty"
        return "removed"


def _has_any_capture(
    cand: CandidateRecord, staging_state: _StagingState | None = None
) -> bool:
    if any(m.capture_phase == "captured" for m in cand.files):
        return True
    if staging_state is None:
        return False
    return bool(staging_state.ready_entries) or staging_state.source_exists


def _finish_verified_target(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    *,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> PlanOutcome:
    """Verify published target, remove empty owned staging, and commit final DB state."""
    post_mount, post_err = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=False
    )
    if post_mount is None:
        del post_err
        return "mount_blocked"
    with post_mount:
        target_ok = _verify_dir_matches_plan(
            fs,
            post_mount.child_fds[plan.target_parent_key],
            plan.target_dir_name,
            expected_dev=post_mount.root_dev,
            plan=plan,
        )
        outer_present = (
            fs.lstat_entry(post_mount.child_fds[".staging"], plan.staging_dir_name)
            is not None
        )

    if not target_ok:
        storage.mark_c2_conflict(
            cand.id,
            expected_version=cand.version,
            location=plan.final_location,
            review_reason="source_changed",
            cancel_unstarted_plan=False,
            now=now_iso,
            database=database,
        )
        return "conflict"

    _emit(
        on_transition, "after_verify_target", plan.candidate_id, plan.target_dir_relpath
    )

    if outer_present:
        _emit(
            on_transition,
            "before_remove_staging",
            plan.candidate_id,
            plan.staging_relpath,
        )
        cleanup = _cleanup_empty_owned_staging(
            cfg,
            mount_guard_factory,
            fs,
            plan,
            allow_empty_ready=False,
        )
        if cleanup == "mount_blocked":
            return "mount_blocked"
        if cleanup != "removed":
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location=plan.final_location,
                review_reason="source_changed",
                cancel_unstarted_plan=False,
                now=now_iso,
                database=database,
            )
            return "conflict"
        _emit(
            on_transition,
            "after_remove_staging",
            plan.candidate_id,
            plan.staging_relpath,
        )

    _emit(
        on_transition,
        "before_db_final_commit",
        plan.candidate_id,
        plan.target_dir_relpath,
    )
    if plan.kind == "import":
        storage.commit_import_published(
            cand.id,
            expected_version=cand.version,
            target_dir_relpath=plan.target_dir_relpath,
            now=now_iso,
            database=database,
        )
        outcome: PlanOutcome = "imported"
    else:
        storage.commit_review_placed(
            cand.id,
            expected_version=cand.version,
            review_dir_relpath=plan.target_dir_relpath,
            now=now_iso,
            database=database,
        )
        outcome = "review_placed"
    _emit(
        on_transition,
        "after_db_final_commit",
        plan.candidate_id,
        plan.target_dir_relpath,
    )
    return outcome


def _refresh_execution_plan(
    cand: CandidateRecord,
    plan: _ExecutionPlan,
) -> tuple[_ExecutionPlan, list[CandidateFileRecord]]:
    refreshed_members = tuple(
        sorted(cand.files, key=lambda m: m.source_relpath or m.current_relpath)
    )
    refreshed_plan = _ExecutionPlan(
        kind=plan.kind,
        source_kind=plan.source_kind,
        candidate_id=plan.candidate_id,
        staging_dir_name=plan.staging_dir_name,
        staging_relpath=plan.staging_relpath,
        target_parent_key=plan.target_parent_key,
        target_dir_name=plan.target_dir_name,
        target_dir_relpath=plan.target_dir_relpath,
        final_location=plan.final_location,
        members=refreshed_members,
    )
    refreshed_uncaptured = [
        m for m in refreshed_plan.members if m.capture_phase != "captured"
    ]
    return refreshed_plan, refreshed_uncaptured


def _verify_review_source_dir_matches_plan(
    fs: MediaFilesystem,
    parent_fd: int,
    dir_name: str,
    *,
    expected_dev: int,
    plan: _ExecutionPlan,
) -> bool:
    """Verify `review/<id>` contains the exact planned source files, stats, and SHA-256."""
    try:
        dir_fd, _ = fs.open_dir_nofollow(parent_fd, dir_name, expected_dev=expected_dev)
    except OSError:
        return False
    try:
        entries = fs.list_dir(dir_fd)
        expected_names = sorted(
            name for m in plan.members if (name := _source_basename(m)) is not None
        )
        if entries != expected_names:
            return False
        for m in plan.members:
            src_name = _source_basename(m)
            assert src_name is not None
            assert m.sha256 is not None
            ok, _reason = fs.verify_regular_file(
                dir_fd,
                src_name,
                expected_dev=m.source_dev,
                expected_ino=m.source_ino,
                expected_size=m.size,
                expected_mtime_ns=m.mtime_ns,
                expected_sha256=m.sha256,
            )
            if not ok:
                return False
        return True
    except OSError:
        return False
    finally:
        os.close(dir_fd)


def _open_staged_review_fds(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    plan: _ExecutionPlan,
    staging_state: _StagingState,
) -> tuple[int, int | None, int | None] | None:
    outer_fd: int | None = None
    source_fd: int | None = None
    ready_fd: int | None = None
    try:
        outer_fd, _ = fs.open_dir_nofollow(
            mount.child_fds[".staging"],
            plan.staging_dir_name,
            expected_dev=mount.root_dev,
        )
        if staging_state.source_exists:
            source_fd, _ = fs.open_dir_nofollow(
                outer_fd, _SOURCE_SUBDIR, expected_dev=mount.root_dev
            )
        if staging_state.ready_exists:
            ready_fd, _ = fs.open_dir_nofollow(
                outer_fd, _READY_SUBDIR, expected_dev=mount.root_dev
            )
    except OSError:
        if source_fd is not None:
            os.close(source_fd)
        if outer_fd is not None:
            os.close(outer_fd)
        return None
    return outer_fd, source_fd, ready_fd


def _reconcile_one_staged_review_member(
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    member: CandidateFileRecord,
    *,
    source_fd: int | None,
    ready_fd: int | None,
    source_set: set[str],
    ready_set: set[str],
    now_iso: str,
    database: Path | None,
) -> tuple[CandidateRecord, bool]:
    assert member.dest_basename is not None
    assert member.source_relpath is not None
    assert member.sha256 is not None
    src_name = _source_basename(member)
    assert src_name is not None

    if member.dest_basename in ready_set:
        if src_name in source_set or ready_fd is None:
            return cand, False
        ok, _ = fs.verify_regular_file(
            ready_fd,
            member.dest_basename,
            expected_dev=member.source_dev,
            expected_ino=member.source_ino,
            expected_size=member.size,
            expected_mtime_ns=member.mtime_ns,
            expected_sha256=member.sha256,
        )
        if not ok:
            return cand, False
        if member.capture_phase != "captured":
            staging_member_rel = posixpath.join(
                plan.staging_relpath, _READY_SUBDIR, member.dest_basename
            )
            cand = storage.record_member_captured(
                cand.id,
                expected_version=cand.version,
                source_relpath=member.source_relpath,
                staging_member_relpath=staging_member_rel,
                has_import_plan=True,
                now=now_iso,
                database=database,
            )
        return cand, True

    if (
        member.capture_phase == "captured"
        or source_fd is None
        or src_name not in source_set
    ):
        return cand, False
    ok, _ = fs.verify_regular_file(
        source_fd,
        src_name,
        expected_dev=member.source_dev,
        expected_ino=member.source_ino,
        expected_size=member.size,
        expected_mtime_ns=member.mtime_ns,
        expected_sha256=member.sha256,
    )
    return cand, ok


def _reconcile_staged_review_members(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    staging_state: _StagingState,
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[
    CandidateRecord,
    _ExecutionPlan,
    list[CandidateFileRecord] | None,
    Literal["ok", "conflict_pre_capture", "conflict_post_capture"],
]:
    """Reconcile members once `review/<id>` has been captured into `.staging/<id>/`."""
    opened = _open_staged_review_fds(fs, mount, plan, staging_state)
    if opened is None:
        return cand, plan, None, "conflict_post_capture"
    outer_fd, source_fd, ready_fd = opened
    ready_set = set(staging_state.ready_entries)
    source_set = set(staging_state.source_entries)

    try:
        for member in plan.members:
            cand, member_ok = _reconcile_one_staged_review_member(
                fs,
                cand,
                plan,
                member,
                source_fd=source_fd,
                ready_fd=ready_fd,
                source_set=source_set,
                ready_set=ready_set,
                now_iso=now_iso,
                database=database,
            )
            if not member_ok:
                return cand, plan, None, "conflict_post_capture"
    finally:
        if ready_fd is not None:
            os.close(ready_fd)
        if source_fd is not None:
            os.close(source_fd)
        os.close(outer_fd)

    refreshed_plan, refreshed_uncaptured = _refresh_execution_plan(cand, plan)
    return cand, refreshed_plan, refreshed_uncaptured, "ok"


def _reconcile_review_source_members(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    staging_state: _StagingState,
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[
    CandidateRecord,
    _ExecutionPlan,
    list[CandidateFileRecord] | None,
    Literal["ok", "conflict_pre_capture", "conflict_post_capture"],
]:
    """Reconcile a manually queued `review/<id>` plan across `review/` and `.staging/<id>/`."""
    try:
        review_present = (
            fs.lstat_entry(mount.child_fds["review"], plan.candidate_id) is not None
        )
    except OSError:
        return cand, plan, None, "conflict_pre_capture"

    if staging_state.source_exists or staging_state.ready_exists:
        if review_present:
            return cand, plan, None, "conflict_post_capture"
        return _reconcile_staged_review_members(
            fs,
            mount,
            cand,
            plan,
            staging_state,
            now_iso=now_iso,
            database=database,
        )

    if any(m.capture_phase == "captured" for m in plan.members):
        return cand, plan, None, "conflict_post_capture"
    if not review_present:
        return cand, plan, None, "conflict_pre_capture"
    if not _verify_review_source_dir_matches_plan(
        fs,
        mount.child_fds["review"],
        plan.candidate_id,
        expected_dev=mount.root_dev,
        plan=plan,
    ):
        return cand, plan, None, "conflict_pre_capture"
    return cand, plan, list(plan.members), "ok"


def _reconcile_disk_and_db_members(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    staging_state: _StagingState,
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[
    CandidateRecord,
    _ExecutionPlan,
    list[CandidateFileRecord] | None,
    Literal["ok", "conflict_pre_capture", "conflict_post_capture"],
]:
    """Reconcile per-member capture state across `incoming/` or `review/` and `.staging/.../`."""
    if plan.source_kind == "review":
        return _reconcile_review_source_members(
            fs,
            mount,
            cand,
            plan,
            staging_state,
            now_iso=now_iso,
            database=database,
        )

    ready_set = set(staging_state.ready_entries)
    incoming_fd = mount.child_fds["incoming"]
    staging_root_fd = mount.child_fds[".staging"]

    ready_fd: int | None = None
    outer_fd: int | None = None
    if staging_state.ready_exists:
        try:
            outer_fd, _ = fs.open_dir_nofollow(
                staging_root_fd, plan.staging_dir_name, expected_dev=mount.root_dev
            )
            ready_fd, _ = fs.open_dir_nofollow(
                outer_fd, _READY_SUBDIR, expected_dev=mount.root_dev
            )
        except OSError:
            if outer_fd is not None:
                os.close(outer_fd)
            return cand, plan, None, "conflict_post_capture"

    uncaptured: list[CandidateFileRecord] = []
    any_captured = _has_any_capture(cand, staging_state)

    try:
        for member in plan.members:
            assert member.dest_basename is not None
            assert member.source_relpath is not None
            assert member.sha256 is not None
            if member.dest_basename in ready_set:
                assert ready_fd is not None
                ok, _reason = fs.verify_regular_file(
                    ready_fd,
                    member.dest_basename,
                    expected_dev=member.source_dev,
                    expected_ino=member.source_ino,
                    expected_size=member.size,
                    expected_mtime_ns=member.mtime_ns,
                    expected_sha256=member.sha256,
                )
                if not ok:
                    return cand, plan, None, "conflict_post_capture"
                if member.capture_phase != "captured":
                    staging_member_rel = posixpath.join(
                        plan.staging_relpath, _READY_SUBDIR, member.dest_basename
                    )
                    cand = storage.record_member_captured(
                        cand.id,
                        expected_version=cand.version,
                        source_relpath=member.source_relpath,
                        staging_member_relpath=staging_member_rel,
                        has_import_plan=(plan.kind == "import"),
                        now=now_iso,
                        database=database,
                    )
                    any_captured = True
            else:
                if member.capture_phase == "captured":
                    return cand, plan, None, "conflict_post_capture"
                src_name = _source_basename(member)
                assert src_name is not None
                ok, _reason = fs.verify_regular_file(
                    incoming_fd,
                    src_name,
                    expected_dev=member.source_dev,
                    expected_ino=member.source_ino,
                    expected_size=member.size,
                    expected_mtime_ns=member.mtime_ns,
                    expected_sha256=member.sha256,
                )
                if not ok:
                    return (
                        cand,
                        plan,
                        None,
                        (
                            "conflict_post_capture"
                            if any_captured
                            else "conflict_pre_capture"
                        ),
                    )
                uncaptured.append(member)
    finally:
        if ready_fd is not None:
            os.close(ready_fd)
        if outer_fd is not None:
            os.close(outer_fd)

    # Refresh plan members from updated candidate record if any member commit recovered.
    refreshed_plan, refreshed_uncaptured = _refresh_execution_plan(cand, plan)
    return cand, refreshed_plan, refreshed_uncaptured, "ok"


def _ensure_staging_dirs(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    *,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> Literal["ready", "blocked_space", "conflict", "mount_blocked"]:
    """Revalidate mount+capacity and exclusively create `.staging/<id>[.review]/ready`."""
    mount, err = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=True
    )
    if mount is None:
        if err == "space_reserve":
            loc = "staging" if _has_any_capture(cand) else "incoming"
            storage.mark_candidate_blocked_space(
                cand.id,
                expected_version=cand.version,
                location=loc,
                has_import_plan=(plan.kind == "import"),
                now=now_iso,
                database=database,
            )
            return "blocked_space"
        return "mount_blocked"

    with mount:
        # Re-check target absence before creating staging.
        if _find_target_status(fs, mount, plan) != "absent":
            has_cap = _has_any_capture(cand)
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging" if has_cap else "incoming",
                review_reason="name_collision",
                cancel_unstarted_plan=(not has_cap),
                now=now_iso,
                database=database,
            )
            return "conflict"

        staging_root_fd = mount.child_fds[".staging"]
        outer_st = fs.lstat_entry(staging_root_fd, plan.staging_dir_name)
        if outer_st is None:
            _emit(
                on_transition,
                "before_create_staging",
                plan.candidate_id,
                plan.staging_relpath,
            )
            try:
                fs.mkdir_exclusive(staging_root_fd, plan.staging_dir_name, mode=0o700)
                fs.sync_dir(staging_root_fd)
            except FileExistsError:
                storage.mark_c2_conflict(
                    cand.id,
                    expected_version=cand.version,
                    location="staging",
                    review_reason="source_changed",
                    cancel_unstarted_plan=False,
                    now=now_iso,
                    database=database,
                )
                return "conflict"
            except OSError:
                storage.mark_c2_conflict(
                    cand.id,
                    expected_version=cand.version,
                    location="incoming",
                    review_reason="move_failed",
                    cancel_unstarted_plan=True,
                    now=now_iso,
                    database=database,
                )
                return "conflict"
            _emit(
                on_transition,
                "after_create_staging",
                plan.candidate_id,
                plan.staging_relpath,
            )

        try:
            outer_fd, _ = fs.open_dir_nofollow(
                staging_root_fd, plan.staging_dir_name, expected_dev=mount.root_dev
            )
        except OSError:
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging",
                review_reason="source_changed",
                cancel_unstarted_plan=False,
                now=now_iso,
                database=database,
            )
            return "conflict"
        try:
            ready_st = fs.lstat_entry(outer_fd, _READY_SUBDIR)
            if ready_st is None:
                try:
                    fs.mkdir_exclusive(outer_fd, _READY_SUBDIR, mode=0o700)
                    fs.sync_dir(outer_fd)
                except OSError:
                    storage.mark_c2_conflict(
                        cand.id,
                        expected_version=cand.version,
                        location="staging",
                        review_reason="move_failed",
                        cancel_unstarted_plan=False,
                        now=now_iso,
                        database=database,
                    )
                    return "conflict"
                _emit(
                    on_transition,
                    "after_create_ready_dir",
                    plan.candidate_id,
                    f"{plan.staging_relpath}/{_READY_SUBDIR}",
                )
        finally:
            os.close(outer_fd)
    return "ready"


def _capture_members(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    uncaptured: list[CandidateFileRecord],
    *,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> tuple[
    CandidateRecord, Literal["captured", "blocked_space", "conflict", "mount_blocked"]
]:
    """Capture each planned `source` member atomically into `.staging/.../ready/`."""
    dir_state = _ensure_staging_dirs(
        cfg,
        mount_guard_factory,
        fs,
        cand,
        plan,
        now_iso=now_iso,
        database=database,
        on_transition=on_transition,
    )
    if dir_state != "ready":
        return cand, dir_state

    for member in uncaptured:
        assert member.source_relpath is not None
        assert member.dest_basename is not None
        assert member.sha256 is not None
        src_name = _source_basename(member)
        assert src_name is not None

        mount, err = _open_verified_for_transition(
            cfg, mount_guard_factory, require_capacity=True
        )
        if mount is None:
            if err == "space_reserve":
                has_cap = _has_any_capture(cand)
                cand = storage.mark_candidate_blocked_space(
                    cand.id,
                    expected_version=cand.version,
                    location="staging" if has_cap else "incoming",
                    has_import_plan=(plan.kind == "import"),
                    now=now_iso,
                    database=database,
                )
                return cand, "blocked_space"
            return cand, "mount_blocked"

        has_cap = _has_any_capture(cand)
        rename_failed_reason: str | None = None
        retain_staging_on_error = has_cap
        with mount:
            incoming_fd = mount.child_fds["incoming"]
            ok, _reason = fs.verify_regular_file(
                incoming_fd,
                src_name,
                expected_dev=member.source_dev,
                expected_ino=member.source_ino,
                expected_size=member.size,
                expected_mtime_ns=member.mtime_ns,
                expected_sha256=member.sha256,
            )
            if not ok:
                rename_failed_reason = "source_changed"
            else:
                try:
                    outer_fd, _ = fs.open_dir_nofollow(
                        mount.child_fds[".staging"],
                        plan.staging_dir_name,
                        expected_dev=mount.root_dev,
                    )
                except OSError:
                    rename_failed_reason = "source_changed"
                    retain_staging_on_error = True
                else:
                    try:
                        ready_fd, _ = fs.open_dir_nofollow(
                            outer_fd, _READY_SUBDIR, expected_dev=mount.root_dev
                        )
                    except OSError:
                        os.close(outer_fd)
                        rename_failed_reason = "source_changed"
                        retain_staging_on_error = True
                    else:
                        try:
                            _emit(
                                on_transition,
                                "before_capture_member",
                                plan.candidate_id,
                                member.source_relpath,
                            )
                            try:
                                fs.rename_exclusive(
                                    incoming_fd,
                                    src_name,
                                    ready_fd,
                                    member.dest_basename,
                                )
                            except FileExistsError:
                                rename_failed_reason = "source_changed"
                                retain_staging_on_error = True
                            except OSError:
                                # Covers EXDEV and any other OS rename error: NO copy fallback.
                                rename_failed_reason = "move_failed"
                            else:
                                fs.sync_dir(ready_fd)
                                fs.sync_dir(incoming_fd)
                                _emit(
                                    on_transition,
                                    "after_capture_member_rename",
                                    plan.candidate_id,
                                    member.source_relpath,
                                )
                        finally:
                            os.close(ready_fd)
                            os.close(outer_fd)

        if rename_failed_reason is not None:
            if not retain_staging_on_error:
                _cleanup_empty_owned_staging(
                    cfg,
                    mount_guard_factory,
                    fs,
                    plan,
                    allow_empty_ready=True,
                )
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging" if retain_staging_on_error else "incoming",
                review_reason=rename_failed_reason,
                cancel_unstarted_plan=(not retain_staging_on_error),
                now=now_iso,
                database=database,
            )
            return cand, "conflict"

        staging_member_rel = posixpath.join(
            plan.staging_relpath, _READY_SUBDIR, member.dest_basename
        )
        cand = storage.record_member_captured(
            cand.id,
            expected_version=cand.version,
            source_relpath=member.source_relpath,
            staging_member_relpath=staging_member_rel,
            has_import_plan=(plan.kind == "import"),
            now=now_iso,
            database=database,
        )
        _emit(
            on_transition,
            "after_capture_member_commit",
            plan.candidate_id,
            member.source_relpath,
        )

    return cand, "captured"


def _create_and_rename_review_dir_in_mount(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    plan: _ExecutionPlan,
    *,
    on_transition: TransitionHook | None,
) -> tuple[str | None, bool]:
    """Create `.staging/<id>` if absent and atomically rename `review/<id>` into `source/`."""
    if _find_target_status(fs, mount, plan) != "absent":
        return "name_collision", False
    if not _verify_review_source_dir_matches_plan(
        fs,
        mount.child_fds["review"],
        plan.candidate_id,
        expected_dev=mount.root_dev,
        plan=plan,
    ):
        return "source_changed", False

    staging_root_fd = mount.child_fds[".staging"]
    if fs.lstat_entry(staging_root_fd, plan.staging_dir_name) is None:
        _emit(
            on_transition,
            "before_create_staging",
            plan.candidate_id,
            plan.staging_relpath,
        )
        try:
            fs.mkdir_exclusive(staging_root_fd, plan.staging_dir_name, mode=0o700)
            fs.sync_dir(staging_root_fd)
        except FileExistsError:
            return "source_changed", True
        except OSError:
            return "move_failed", False
        _emit(
            on_transition,
            "after_create_staging",
            plan.candidate_id,
            plan.staging_relpath,
        )

    try:
        outer_fd, _ = fs.open_dir_nofollow(
            staging_root_fd, plan.staging_dir_name, expected_dev=mount.root_dev
        )
    except OSError:
        return "source_changed", True

    try:
        _emit(
            on_transition,
            "before_capture_review_dir",
            plan.candidate_id,
            f"review/{plan.candidate_id}",
        )
        review_fd = mount.child_fds["review"]
        try:
            fs.rename_exclusive(review_fd, plan.candidate_id, outer_fd, _SOURCE_SUBDIR)
        except FileExistsError:
            return "source_changed", True
        except OSError:
            return "move_failed", False
        fs.sync_dir(outer_fd)
        fs.sync_dir(review_fd)
        _emit(
            on_transition,
            "after_capture_review_dir",
            plan.candidate_id,
            f"{plan.staging_relpath}/{_SOURCE_SUBDIR}",
        )
        return None, False
    finally:
        os.close(outer_fd)


def _capture_review_dir_to_staging(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    *,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> tuple[
    CandidateRecord,
    Literal["captured_dir", "blocked_space", "conflict", "mount_blocked"],
]:
    """Atomically rename owned `review/<id>` into `.staging/<id>/source` after mount+capacity checks."""
    mount, err = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=True
    )
    if mount is None:
        if err == "space_reserve":
            cand = storage.mark_candidate_blocked_space(
                cand.id,
                expected_version=cand.version,
                location="review",
                has_import_plan=True,
                now=now_iso,
                database=database,
            )
            return cand, "blocked_space"
        return cand, "mount_blocked"

    with mount:
        fail_reason, retain_staging = _create_and_rename_review_dir_in_mount(
            fs, mount, plan, on_transition=on_transition
        )

    if fail_reason is not None:
        if not retain_staging:
            _cleanup_empty_owned_staging(
                cfg,
                mount_guard_factory,
                fs,
                plan,
                allow_empty_ready=False,
            )
        storage.mark_c2_conflict(
            cand.id,
            expected_version=cand.version,
            location="staging" if retain_staging else "review",
            review_reason=fail_reason,
            cancel_unstarted_plan=(not retain_staging),
            now=now_iso,
            database=database,
        )
        return cand, "conflict"

    cand, _ = storage.advance_import_plan_phase(
        cand.id,
        expected_version=cand.version,
        new_phase="capturing",
        new_state="staging",
        now=now_iso,
        database=database,
    )
    _emit(
        on_transition,
        "after_capture_review_dir_commit",
        plan.candidate_id,
        f"{plan.staging_relpath}/{_SOURCE_SUBDIR}",
    )
    return cand, "captured_dir"


def _ensure_staging_ready_subdir(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    *,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> tuple[
    CandidateRecord, Literal["ready", "blocked_space", "conflict", "mount_blocked"]
]:
    """Create `.staging/<id>/ready` inside an already-captured staging directory."""
    mount, err = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=True
    )
    if mount is None:
        if err == "space_reserve":
            cand = storage.mark_candidate_blocked_space(
                cand.id,
                expected_version=cand.version,
                location="staging",
                has_import_plan=True,
                now=now_iso,
                database=database,
            )
            return cand, "blocked_space"
        return cand, "mount_blocked"

    with mount:
        try:
            outer_fd, _ = fs.open_dir_nofollow(
                mount.child_fds[".staging"],
                plan.staging_dir_name,
                expected_dev=mount.root_dev,
            )
        except OSError:
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging",
                review_reason="source_changed",
                cancel_unstarted_plan=False,
                now=now_iso,
                database=database,
            )
            return cand, "conflict"
        try:
            if fs.lstat_entry(outer_fd, _READY_SUBDIR) is None:
                try:
                    fs.mkdir_exclusive(outer_fd, _READY_SUBDIR, mode=0o700)
                    fs.sync_dir(outer_fd)
                except OSError:
                    storage.mark_c2_conflict(
                        cand.id,
                        expected_version=cand.version,
                        location="staging",
                        review_reason="move_failed",
                        cancel_unstarted_plan=False,
                        now=now_iso,
                        database=database,
                    )
                    return cand, "conflict"
                _emit(
                    on_transition,
                    "after_create_ready_dir",
                    plan.candidate_id,
                    f"{plan.staging_relpath}/{_READY_SUBDIR}",
                )
        finally:
            os.close(outer_fd)
    return cand, "ready"


def _move_staged_source_member_to_ready(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    plan: _ExecutionPlan,
    member: CandidateFileRecord,
    *,
    on_transition: TransitionHook | None,
) -> str | None:
    """Verify one file in `.staging/<id>/source/` and rename it exclusively to `ready/`."""
    assert member.source_relpath is not None
    assert member.dest_basename is not None
    assert member.sha256 is not None
    src_name = _source_basename(member)
    assert src_name is not None
    outer_fd: int | None = None
    source_fd: int | None = None
    ready_fd: int | None = None
    try:
        outer_fd, _ = fs.open_dir_nofollow(
            mount.child_fds[".staging"],
            plan.staging_dir_name,
            expected_dev=mount.root_dev,
        )
        source_fd, _ = fs.open_dir_nofollow(
            outer_fd, _SOURCE_SUBDIR, expected_dev=mount.root_dev
        )
        ready_fd, _ = fs.open_dir_nofollow(
            outer_fd, _READY_SUBDIR, expected_dev=mount.root_dev
        )
        ok, _ = fs.verify_regular_file(
            source_fd,
            src_name,
            expected_dev=member.source_dev,
            expected_ino=member.source_ino,
            expected_size=member.size,
            expected_mtime_ns=member.mtime_ns,
            expected_sha256=member.sha256,
        )
        if not ok:
            return "source_changed"
        _emit(
            on_transition,
            "before_capture_member",
            plan.candidate_id,
            member.source_relpath,
        )
        try:
            fs.rename_exclusive(source_fd, src_name, ready_fd, member.dest_basename)
        except FileExistsError:
            return "source_changed"
        except OSError:
            return "move_failed"
        fs.sync_dir(ready_fd)
        fs.sync_dir(source_fd)
        _emit(
            on_transition,
            "after_capture_member_rename",
            plan.candidate_id,
            member.source_relpath,
        )
        return None
    except OSError:
        return "source_changed"
    finally:
        if ready_fd is not None:
            os.close(ready_fd)
        if source_fd is not None:
            os.close(source_fd)
        if outer_fd is not None:
            os.close(outer_fd)


def _remove_empty_staging_source(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    *,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> Literal["removed", "conflict", "mount_blocked"]:
    """Remove empty `.staging/<id>/source` after all members moved into `ready/`."""
    mount, _ = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=False
    )
    if mount is None:
        return "mount_blocked"
    with mount:
        try:
            outer_fd, _ = fs.open_dir_nofollow(
                mount.child_fds[".staging"],
                plan.staging_dir_name,
                expected_dev=mount.root_dev,
            )
        except OSError:
            outer_fd = None
        if outer_fd is not None:
            try:
                source_st = fs.lstat_entry(outer_fd, _SOURCE_SUBDIR)
            finally:
                os.close(outer_fd)
            if source_st is None:
                return "removed"
            try:
                fs.rmdir_owned_staging(
                    mount, plan.staging_dir_name, sub_name=_SOURCE_SUBDIR
                )
            except OSError:
                storage.mark_c2_conflict(
                    cand.id,
                    expected_version=cand.version,
                    location="staging",
                    review_reason="source_changed",
                    cancel_unstarted_plan=False,
                    now=now_iso,
                    database=database,
                )
                return "conflict"
            _emit(
                on_transition,
                "after_remove_staging_source",
                plan.candidate_id,
                f"{plan.staging_relpath}/{_SOURCE_SUBDIR}",
            )
            return "removed"
    storage.mark_c2_conflict(
        cand.id,
        expected_version=cand.version,
        location="staging",
        review_reason="source_changed",
        cancel_unstarted_plan=False,
        now=now_iso,
        database=database,
    )
    return "conflict"


def _capture_review_plan(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    uncaptured: list[CandidateFileRecord],
    *,
    source_in_staging: bool,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> tuple[
    CandidateRecord, Literal["captured", "blocked_space", "conflict", "mount_blocked"]
]:
    """Capture `review/<id>` into `.staging/<id>/source`, rename members to `ready/`, clean `source/`."""
    if not source_in_staging and uncaptured:
        cand, dir_res = _capture_review_dir_to_staging(
            cfg,
            mount_guard_factory,
            fs,
            cand,
            plan,
            now_iso=now_iso,
            database=database,
            on_transition=on_transition,
        )
        if dir_res != "captured_dir":
            return cand, dir_res
        source_in_staging = True

    if uncaptured:
        cand, ready_res = _ensure_staging_ready_subdir(
            cfg,
            mount_guard_factory,
            fs,
            cand,
            plan,
            now_iso=now_iso,
            database=database,
            on_transition=on_transition,
        )
        if ready_res != "ready":
            return cand, ready_res

        for member in uncaptured:
            assert member.source_relpath is not None
            assert member.dest_basename is not None
            mount, err = _open_verified_for_transition(
                cfg, mount_guard_factory, require_capacity=True
            )
            if mount is None:
                if err == "space_reserve":
                    cand = storage.mark_candidate_blocked_space(
                        cand.id,
                        expected_version=cand.version,
                        location="staging",
                        has_import_plan=True,
                        now=now_iso,
                        database=database,
                    )
                    return cand, "blocked_space"
                return cand, "mount_blocked"
            with mount:
                err_reason = _move_staged_source_member_to_ready(
                    fs, mount, plan, member, on_transition=on_transition
                )
            if err_reason is not None:
                storage.mark_c2_conflict(
                    cand.id,
                    expected_version=cand.version,
                    location="staging",
                    review_reason=err_reason,
                    cancel_unstarted_plan=False,
                    now=now_iso,
                    database=database,
                )
                return cand, "conflict"
            staging_member_rel = posixpath.join(
                plan.staging_relpath, _READY_SUBDIR, member.dest_basename
            )
            cand = storage.record_member_captured(
                cand.id,
                expected_version=cand.version,
                source_relpath=member.source_relpath,
                staging_member_relpath=staging_member_rel,
                has_import_plan=True,
                now=now_iso,
                database=database,
            )
            _emit(
                on_transition,
                "after_capture_member_commit",
                plan.candidate_id,
                member.source_relpath,
            )

    if source_in_staging:
        rm_res = _remove_empty_staging_source(
            cfg,
            mount_guard_factory,
            fs,
            cand,
            plan,
            now_iso=now_iso,
            database=database,
            on_transition=on_transition,
        )
        if rm_res != "removed":
            return cand, rm_res

    return cand, "captured"


def _publish_staged_plan(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    import_plan: ImportPlanRecord | None,
    plan: _ExecutionPlan,
    *,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> PlanOutcome:
    """Verify full staging group, advance phases, exclusively publish, verify target, and commit."""
    # Step A: Full-group verification in owned staging before advancing to captured/prepared.
    verify_mount, _ = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=False
    )
    if verify_mount is None:
        return "mount_blocked"
    with verify_mount:
        staging_ok = _verify_staging_ready_matches_plan(fs, verify_mount, plan)
    if not staging_ok:
        storage.mark_c2_conflict(
            cand.id,
            expected_version=cand.version,
            location="staging",
            review_reason="source_changed",
            cancel_unstarted_plan=False,
            now=now_iso,
            database=database,
        )
        return "conflict"

    if plan.kind == "import":
        assert import_plan is not None
        if import_plan.phase in ("planned", "capturing"):
            cand, import_plan = storage.advance_import_plan_phase(
                cand.id,
                expected_version=cand.version,
                new_phase="captured",
                new_state="staging",
                now=now_iso,
                database=database,
            )
        _emit(
            on_transition,
            "after_capture_complete",
            plan.candidate_id,
            plan.staging_relpath,
        )
        if import_plan.phase == "captured":
            cand, import_plan = storage.advance_import_plan_phase(
                cand.id,
                expected_version=cand.version,
                new_phase="prepared",
                new_state="staging",
                now=now_iso,
                database=database,
            )
        _emit(on_transition, "after_prepare", plan.candidate_id, plan.staging_relpath)
    else:
        _emit(
            on_transition,
            "after_capture_complete",
            plan.candidate_id,
            plan.staging_relpath,
        )

    # Step B: Pre-publish MountGuard + capacity revalidation + re-verification + target absent check.
    pub_mount, pub_err = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=True
    )
    if pub_mount is None:
        if pub_err == "space_reserve":
            storage.mark_candidate_blocked_space(
                cand.id,
                expected_version=cand.version,
                location="staging",
                has_import_plan=(plan.kind == "import"),
                now=now_iso,
                database=database,
            )
            return "blocked_space"
        return "mount_blocked"

    with pub_mount:
        if not _verify_staging_ready_matches_plan(fs, pub_mount, plan):
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging",
                review_reason="source_changed",
                cancel_unstarted_plan=False,
                now=now_iso,
                database=database,
            )
            return "conflict"

        if _find_target_status(fs, pub_mount, plan) != "absent":
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging",
                review_reason="name_collision",
                cancel_unstarted_plan=False,
                now=now_iso,
                database=database,
            )
            return "conflict"

        if cand.state != "publishing":
            if plan.kind == "import":
                cand, import_plan = storage.advance_import_plan_phase(
                    cand.id,
                    expected_version=cand.version,
                    new_phase="prepared",
                    new_state="publishing",
                    now=now_iso,
                    database=database,
                )
            else:
                cand = storage.mark_review_plan_publishing(
                    cand.id,
                    expected_version=cand.version,
                    now=now_iso,
                    database=database,
                )

        try:
            outer_fd, _ = fs.open_dir_nofollow(
                pub_mount.child_fds[".staging"],
                plan.staging_dir_name,
                expected_dev=pub_mount.root_dev,
            )
        except OSError:
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging",
                review_reason="source_changed",
                cancel_unstarted_plan=False,
                now=now_iso,
                database=database,
            )
            return "conflict"

        try:
            _emit(
                on_transition,
                "before_publish_rename",
                plan.candidate_id,
                plan.target_dir_relpath,
            )
            target_parent_fd = pub_mount.child_fds[plan.target_parent_key]
            try:
                fs.rename_exclusive(
                    outer_fd,
                    _READY_SUBDIR,
                    target_parent_fd,
                    plan.target_dir_name,
                )
            except FileExistsError:
                storage.mark_c2_conflict(
                    cand.id,
                    expected_version=cand.version,
                    location="staging",
                    review_reason="name_collision",
                    cancel_unstarted_plan=False,
                    now=now_iso,
                    database=database,
                )
                return "conflict"
            except OSError:
                # Covers EXDEV and any other OS rename error: NO copy or overwrite fallback.
                storage.mark_c2_conflict(
                    cand.id,
                    expected_version=cand.version,
                    location="staging",
                    review_reason="move_failed",
                    cancel_unstarted_plan=False,
                    now=now_iso,
                    database=database,
                )
                return "conflict"
            fs.sync_dir(target_parent_fd)
            fs.sync_dir(outer_fd)
        finally:
            os.close(outer_fd)

    _emit(
        on_transition,
        "after_publish_rename",
        plan.candidate_id,
        plan.target_dir_relpath,
    )

    # Step C: Post-publish target verification -> remove empty owned staging -> final DB commit.
    return _finish_verified_target(
        cfg,
        mount_guard_factory,
        fs,
        cand,
        plan,
        now_iso=now_iso,
        database=database,
        on_transition=on_transition,
    )


def _handle_non_absent_target_conflict(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    staging_state: _StagingState,
    *,
    now_iso: str,
    database: Path | None,
) -> PlanOutcome:
    has_cap = _has_any_capture(cand, staging_state)
    if not has_cap and staging_state.outer_exists:
        _cleanup_empty_owned_staging(
            cfg,
            mount_guard_factory,
            fs,
            plan,
            allow_empty_ready=(plan.source_kind == "incoming"),
        )
    reason = (
        "source_changed"
        if cand.state == "publishing" and not staging_state.ready_exists
        else "name_collision"
    )
    loc = (
        plan.final_location
        if cand.state == "publishing" and not staging_state.outer_exists
        else ("staging" if has_cap else plan.source_kind)
    )
    storage.mark_c2_conflict(
        cand.id,
        expected_version=cand.version,
        location=loc,
        review_reason=reason,
        cancel_unstarted_plan=(not has_cap),
        now=now_iso,
        database=database,
    )
    return "conflict"


def _handle_reconcile_member_conflict(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    staging_state: _StagingState,
    reconcile_status: Literal["conflict_pre_capture", "conflict_post_capture"],
    *,
    now_iso: str,
    database: Path | None,
) -> PlanOutcome:
    if reconcile_status == "conflict_pre_capture":
        if staging_state.outer_exists:
            _cleanup_empty_owned_staging(
                cfg,
                mount_guard_factory,
                fs,
                plan,
                allow_empty_ready=(plan.source_kind == "incoming"),
            )
        storage.mark_c2_conflict(
            cand.id,
            expected_version=cand.version,
            location=plan.source_kind,
            review_reason="source_changed",
            cancel_unstarted_plan=True,
            now=now_iso,
            database=database,
        )
        return "conflict"
    storage.mark_c2_conflict(
        cand.id,
        expected_version=cand.version,
        location="staging",
        review_reason="source_changed",
        cancel_unstarted_plan=False,
        now=now_iso,
        database=database,
    )
    return "conflict"


def _inspect_plan_state(
    fs: MediaFilesystem,
    inspect_mount: VerifiedMount,
    cand: CandidateRecord,
    plan: _ExecutionPlan,
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[
    CandidateRecord,
    _ExecutionPlan,
    TargetStatus,
    _StagingState,
    bool,
    list[CandidateFileRecord] | None,
    Literal["ok", "conflict_pre_capture", "conflict_post_capture"],
]:
    target_status = _find_target_status(fs, inspect_mount, plan)
    staging_state = _inspect_staging(fs, inspect_mount, plan)
    if staging_state.unexpected:
        return (
            cand,
            plan,
            target_status,
            staging_state,
            False,
            None,
            "conflict_post_capture",
        )

    post_publish_recovered = False
    if (
        target_status == "exact_dir"
        and not staging_state.ready_exists
        and not staging_state.source_exists
    ):
        target_matches = _verify_dir_matches_plan(
            fs,
            inspect_mount.child_fds[plan.target_parent_key],
            plan.target_dir_name,
            expected_dev=inspect_mount.root_dev,
            plan=plan,
        )
        source_still_present = _any_planned_inode_in_source(fs, inspect_mount, plan)
        post_publish_recovered = target_matches and not source_still_present

    if target_status != "absent":
        return (
            cand,
            plan,
            target_status,
            staging_state,
            post_publish_recovered,
            None,
            "ok",
        )

    if cand.state == "publishing" and not staging_state.ready_exists:
        return (
            cand,
            plan,
            target_status,
            staging_state,
            False,
            None,
            "conflict_post_capture",
        )

    cand, plan, uncaptured, reconcile_status = _reconcile_disk_and_db_members(
        fs,
        inspect_mount,
        cand,
        plan,
        staging_state,
        now_iso=now_iso,
        database=database,
    )
    return (
        cand,
        plan,
        target_status,
        staging_state,
        False,
        uncaptured,
        reconcile_status,
    )


def _reconcile_one_plan(
    cfg: MediaConfig,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    cand: CandidateRecord,
    import_plan: ImportPlanRecord | None,
    *,
    now_iso: str,
    database: Path | None,
    on_transition: TransitionHook | None,
) -> PlanOutcome:
    """Execute or recover one durable C1/manual import plan or review placement plan."""
    plan, plan_err = _build_execution_plan(cand, import_plan)
    if plan is None:
        has_cap = _has_any_capture(cand)
        loc = (
            "staging"
            if has_cap
            else ("review" if cand.location == "review" else "incoming")
        )
        storage.mark_c2_conflict(
            cand.id,
            expected_version=cand.version,
            location=loc,
            review_reason=plan_err or "move_failed",
            cancel_unstarted_plan=(not has_cap),
            now=now_iso,
            database=database,
        )
        return "conflict"

    # Phase 1: Read-only mount, target, and staging inspection for deterministic recovery.
    inspect_mount, _ = _open_verified_for_transition(
        cfg, mount_guard_factory, require_capacity=False
    )
    if inspect_mount is None:
        return "mount_blocked"

    with inspect_mount:
        if any(m.source_dev != inspect_mount.root_dev for m in plan.members):
            has_cap = _has_any_capture(cand)
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging" if has_cap else plan.source_kind,
                review_reason="move_failed",
                cancel_unstarted_plan=(not has_cap),
                now=now_iso,
                database=database,
            )
            return "conflict"

        (
            cand,
            plan,
            target_status,
            staging_state,
            post_publish_recovered,
            uncaptured,
            reconcile_status,
        ) = _inspect_plan_state(
            fs,
            inspect_mount,
            cand,
            plan,
            now_iso=now_iso,
            database=database,
        )

    if staging_state.unexpected:
        storage.mark_c2_conflict(
            cand.id,
            expected_version=cand.version,
            location="staging",
            review_reason="source_changed",
            cancel_unstarted_plan=False,
            now=now_iso,
            database=database,
        )
        return "conflict"

    if post_publish_recovered:
        return _finish_verified_target(
            cfg,
            mount_guard_factory,
            fs,
            cand,
            plan,
            now_iso=now_iso,
            database=database,
            on_transition=on_transition,
        )

    if target_status != "absent":
        return _handle_non_absent_target_conflict(
            cfg,
            mount_guard_factory,
            fs,
            cand,
            plan,
            staging_state,
            now_iso=now_iso,
            database=database,
        )

    if reconcile_status != "ok":
        return _handle_reconcile_member_conflict(
            cfg,
            mount_guard_factory,
            fs,
            cand,
            plan,
            staging_state,
            reconcile_status,
            now_iso=now_iso,
            database=database,
        )

    # Phase 2: Capture any remaining `source` members (and clean staging source subdir for review plans).
    if plan.source_kind == "review" and (uncaptured or staging_state.source_exists):
        cand, cap_status = _capture_review_plan(
            cfg,
            mount_guard_factory,
            fs,
            cand,
            plan,
            uncaptured or [],
            source_in_staging=staging_state.source_exists,
            now_iso=now_iso,
            database=database,
            on_transition=on_transition,
        )
        if cap_status != "captured":
            return cap_status
        import_plan = storage.get_import_plan(cand.id, database=database)
    elif uncaptured:
        cand, cap_status = _capture_members(
            cfg,
            mount_guard_factory,
            fs,
            cand,
            plan,
            uncaptured,
            now_iso=now_iso,
            database=database,
            on_transition=on_transition,
        )
        if cap_status != "captured":
            return cap_status
        if plan.kind == "import":
            import_plan = storage.get_import_plan(cand.id, database=database)

    # Phase 3: Full-group verify, prepare, exclusively publish, post-verify, remove empty staging, commit.
    return _publish_staged_plan(
        cfg,
        mount_guard_factory,
        fs,
        cand,
        import_plan,
        plan,
        now_iso=now_iso,
        database=database,
        on_transition=on_transition,
    )


def execute_c2_plans(
    cfg: MediaConfig,
    *,
    mount_guard_factory: MountGuardFactory = MountGuard,
    fs: MediaFilesystem | None = None,
    now_iso: str,
    database: Path | None = None,
    on_transition: TransitionHook | None = None,
    only_candidate_ids: Collection[str] | None = None,
    holds: Holds,
) -> C2Summary:
    """Execute and recover durable C2 import plans and review placement plans.

    `holds` is the removal hold view the caller read inside the reconcile gate: a plan
    with a held member is left untouched this pass.
    """
    active_fs: MediaFilesystem = PosixMediaFilesystem() if fs is None else fs
    pending = tuple(
        (c, p)
        for c, p in storage.list_c2_candidates(database=database)
        if not holds.covers(c.files)
    )
    if only_candidate_ids is not None:
        allowed = frozenset(only_candidate_ids)
        pending = tuple((c, p) for c, p in pending if c.id in allowed)
    if not pending:
        return C2Summary()

    imported = 0
    review_placed = 0
    blocked_space = 0
    conflicts = 0

    for cand, import_plan in pending:
        outcome = _reconcile_one_plan(
            cfg,
            mount_guard_factory,
            active_fs,
            cand,
            import_plan,
            now_iso=now_iso,
            database=database,
            on_transition=on_transition,
        )
        if outcome == "mount_blocked":
            return C2Summary(
                imported=imported,
                review_placed=review_placed,
                blocked_space=blocked_space,
                conflicts=conflicts,
                mount_blocked=True,
                mount_reason="mount_blocked",
            )
        if outcome == "imported":
            imported += 1
        elif outcome == "review_placed":
            review_placed += 1
        elif outcome == "blocked_space":
            blocked_space += 1
        elif outcome == "conflict":
            conflicts += 1

    return C2Summary(
        imported=imported,
        review_placed=review_placed,
        blocked_space=blocked_space,
        conflicts=conflicts,
    )
