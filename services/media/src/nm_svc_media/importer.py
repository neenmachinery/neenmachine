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
from .discovery import stat_regular_file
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
PlanOutcome = Literal[
    "imported", "review_placed", "blocked_space", "conflict", "mount_blocked"
]
TargetStatus = Literal["absent", "exact_dir", "collision"]

_READY_SUBDIR = "ready"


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


def _source_basename(member: CandidateFileRecord) -> str | None:
    if member.source_relpath is None:
        return None
    parts = member.source_relpath.split("/")
    if len(parts) != 2 or parts[0] != "incoming":
        return None
    try:
        return validate_basename(parts[1])
    except ValidationError:
        return None


def _is_safe_review_dest(name: str) -> bool:
    try:
        validated = validate_basename(name)
    except ValidationError:
        return False
    if validated is None or validated.startswith("."):
        return False
    return len(validated.encode("utf-8")) <= MAX_FILENAME_BYTES


def _build_execution_plan(
    cand: CandidateRecord,
    import_plan: ImportPlanRecord | None,
) -> tuple[_ExecutionPlan | None, str | None]:
    """Validate and derive the immutable C2 execution plan from durable SQLite rows."""
    if not cand.files:
        return None, "move_failed"

    ordered = tuple(
        sorted(cand.files, key=lambda m: m.source_relpath or m.current_relpath)
    )
    seen_dests: set[str] = set()
    for m in ordered:
        if _source_basename(m) is None or m.dest_basename is None or m.sha256 is None:
            return None, "move_failed"
        dest_key = m.dest_basename.casefold()
        if dest_key in seen_dests:
            return None, "name_collision"
        seen_dests.add(dest_key)

    if import_plan is not None:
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
        for m in ordered:
            assert m.dest_basename is not None
            if not is_safe_library_component(m.dest_basename):
                return None, "name_collision"
        if sum(1 for m in ordered if m.dest_basename == video_dest) != 1:
            return None, "name_collision"
        return (
            _ExecutionPlan(
                kind="import",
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

    if cand.review_reason not in REVIEW_REASONS:
        return None, "move_failed"
    for m in ordered:
        assert m.dest_basename is not None
        if not _is_safe_review_dest(m.dest_basename):
            return None, "name_collision"
    staging_dir_name = f"{cand.id}.review"
    if not is_owned_staging_dir_name(staging_dir_name):
        return None, "move_failed"
    return (
        _ExecutionPlan(
            kind="review",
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


def _inspect_staging(
    fs: MediaFilesystem,
    mount: VerifiedMount,
    plan: _ExecutionPlan,
) -> _StagingState:
    """Inspect `.staging/<id>[.review]` and its `ready/` child without following links."""
    staging_root_fd = mount.child_fds[".staging"]
    try:
        outer_st = fs.lstat_entry(staging_root_fd, plan.staging_dir_name)
    except OSError:
        return _StagingState(
            outer_exists=True, ready_exists=False, ready_entries=(), unexpected=True
        )
    if outer_st is None:
        return _StagingState(
            outer_exists=False, ready_exists=False, ready_entries=(), unexpected=False
        )
    if (
        stat.S_ISLNK(outer_st.st_mode)
        or not stat.S_ISDIR(outer_st.st_mode)
        or outer_st.st_dev != mount.root_dev
    ):
        return _StagingState(
            outer_exists=True, ready_exists=False, ready_entries=(), unexpected=True
        )

    try:
        outer_fd, _ = fs.open_dir_nofollow(
            staging_root_fd, plan.staging_dir_name, expected_dev=mount.root_dev
        )
    except OSError:
        return _StagingState(
            outer_exists=True, ready_exists=False, ready_entries=(), unexpected=True
        )
    try:
        outer_entries = fs.list_dir(outer_fd)
        if not outer_entries:
            return _StagingState(
                outer_exists=True,
                ready_exists=False,
                ready_entries=(),
                unexpected=False,
            )
        if outer_entries != [_READY_SUBDIR]:
            return _StagingState(
                outer_exists=True,
                ready_exists=False,
                ready_entries=(),
                unexpected=True,
            )
        ready_st = fs.lstat_entry(outer_fd, _READY_SUBDIR)
        if (
            ready_st is None
            or stat.S_ISLNK(ready_st.st_mode)
            or not stat.S_ISDIR(ready_st.st_mode)
            or ready_st.st_dev != mount.root_dev
        ):
            return _StagingState(
                outer_exists=True,
                ready_exists=False,
                ready_entries=(),
                unexpected=True,
            )
        ready_fd, _ = fs.open_dir_nofollow(
            outer_fd, _READY_SUBDIR, expected_dev=mount.root_dev
        )
        try:
            ready_entries = fs.list_dir(ready_fd)
        finally:
            os.close(ready_fd)
    except OSError:
        return _StagingState(
            outer_exists=True, ready_exists=False, ready_entries=(), unexpected=True
        )
    finally:
        os.close(outer_fd)

    expected_dests = {m.dest_basename for m in plan.members}
    if any(name not in expected_dests for name in ready_entries):
        return _StagingState(
            outer_exists=True,
            ready_exists=True,
            ready_entries=tuple(ready_entries),
            unexpected=True,
        )
    return _StagingState(
        outer_exists=True,
        ready_exists=True,
        ready_entries=tuple(ready_entries),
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


def _any_planned_inode_in_incoming(
    mount: VerifiedMount,
    plan: _ExecutionPlan,
) -> bool:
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
    return staging_state is not None and bool(staging_state.ready_entries)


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
    """Reconcile per-member capture state across `incoming/` and `.staging/.../ready/`."""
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
    refreshed_members = tuple(
        sorted(cand.files, key=lambda m: m.source_relpath or m.current_relpath)
    )
    refreshed_plan = _ExecutionPlan(
        kind=plan.kind,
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
    """Execute or recover one durable C1 import plan or review placement plan."""
    plan, plan_err = _build_execution_plan(cand, import_plan)
    if plan is None:
        has_cap = _has_any_capture(cand)
        storage.mark_c2_conflict(
            cand.id,
            expected_version=cand.version,
            location="staging" if has_cap else "incoming",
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
        # Cross-device plan members fail closed without touching disk.
        if any(m.source_dev != inspect_mount.root_dev for m in plan.members):
            has_cap = _has_any_capture(cand)
            storage.mark_c2_conflict(
                cand.id,
                expected_version=cand.version,
                location="staging" if has_cap else "incoming",
                review_reason="move_failed",
                cancel_unstarted_plan=(not has_cap),
                now=now_iso,
                database=database,
            )
            return "conflict"

        target_status = _find_target_status(fs, inspect_mount, plan)
        staging_state = _inspect_staging(fs, inspect_mount, plan)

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

        if target_status == "exact_dir" and not staging_state.ready_exists:
            target_matches = _verify_dir_matches_plan(
                fs,
                inspect_mount.child_fds[plan.target_parent_key],
                plan.target_dir_name,
                expected_dev=inspect_mount.root_dev,
                plan=plan,
            )
            source_still_present = _any_planned_inode_in_incoming(inspect_mount, plan)
            post_publish_recovered = target_matches and not source_still_present
        else:
            post_publish_recovered = False

        if target_status == "absent":
            if cand.state == "publishing" and not staging_state.ready_exists:
                reconcile_status: Literal[
                    "ok", "conflict_pre_capture", "conflict_post_capture"
                ] = "conflict_post_capture"
                uncaptured: list[CandidateFileRecord] | None = None
            else:
                cand, plan, uncaptured, reconcile_status = (
                    _reconcile_disk_and_db_members(
                        fs,
                        inspect_mount,
                        cand,
                        plan,
                        staging_state,
                        now_iso=now_iso,
                        database=database,
                    )
                )
        else:
            reconcile_status = "ok"
            uncaptured = None

    # Handle post-publish recovery convergence outside the inspection mount handle.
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

    # Handle target collision or post-publish target tampering.
    if target_status != "absent":
        has_cap = _has_any_capture(cand, staging_state)
        if not has_cap and staging_state.outer_exists:
            _cleanup_empty_owned_staging(
                cfg,
                mount_guard_factory,
                fs,
                plan,
                allow_empty_ready=True,
            )
        reason = (
            "source_changed"
            if cand.state == "publishing" and not staging_state.ready_exists
            else "name_collision"
        )
        loc = (
            plan.final_location
            if cand.state == "publishing" and not staging_state.outer_exists
            else ("staging" if has_cap else "incoming")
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

    # Handle pre-capture or post-capture member identity conflicts.
    if reconcile_status == "conflict_pre_capture":
        if staging_state.outer_exists:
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
            location="incoming",
            review_reason="source_changed",
            cancel_unstarted_plan=True,
            now=now_iso,
            database=database,
        )
        return "conflict"
    if reconcile_status == "conflict_post_capture":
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

    # Phase 2: Capture any remaining `source` members.
    if uncaptured:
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
) -> C2Summary:
    """Execute and recover durable C2 import plans and review placement plans."""
    active_fs: MediaFilesystem = PosixMediaFilesystem() if fs is None else fs
    pending = storage.list_c2_candidates(database=database)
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
