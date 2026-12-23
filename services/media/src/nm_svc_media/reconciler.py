"""Serialized C1 media reconciler: discovery, stability, hashing, parsing, matching, and planning.

C1 has strictly read-only filesystem access via verified `MountGuard` directory descriptors.
It never renames, moves, unlinks, creates directories, publishes movies, triggers Jellyfin
refreshes, or posts to timeline. Unmatched, ambiguous, colliding, or metadata-unavailable
groups commit a complete immutable C2 review placement plan (`state=staging, location=incoming`).
"""

from __future__ import annotations

import errno
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import storage
from .config import CapacityState, MediaConfig, evaluate_capacity, load_config
from .discovery import (
    DiscoveredGroup,
    HashChunkHook,
    ObservedFile,
    hash_observed_file,
    scan_incoming,
    scan_review_directories,
    stat_regular_file,
)
from .jellyfin import JellyfinClient
from .matching import (
    ParsedFilename,
    build_library_target,
    decide_jellyfin_match,
    parse_movie_filename,
)
from .model import CandidateFileInput, CandidateRecord, ConflictError
from .mount import MountGuard

logger = logging.getLogger("nm_core.media")
_RECONCILE_LOCK = threading.Lock()

ConfigLoader = Callable[[], MediaConfig]
MountGuardFactory = Callable[[MediaConfig], MountGuard]
ClockFn = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class ReconcileSummary:
    """Metadata-only summary of one C1 reconciler pass (no paths, titles, or secrets)."""

    skipped_reason: str | None = None
    capacity_state: CapacityState = "unknown"
    discovered_groups: int = 0
    observing: int = 0
    planned_imports: int = 0
    planned_reviews: int = 0
    conflicts: int = 0
    review_verified: int = 0


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_utc(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _to_observing_inputs(members: tuple[ObservedFile, ...]) -> list[CandidateFileInput]:
    return [
        CandidateFileInput(
            kind=m.kind,
            current_relpath=m.relpath,
            source_dev=m.source_dev,
            source_ino=m.source_ino,
            size=m.size,
            mtime_ns=m.mtime_ns,
            sha256=None,
            capture_phase="source",
            source_relpath=None,
            dest_basename=None,
        )
        for m in members
    ]


def _to_review_plan_inputs(
    hashed: list[tuple[ObservedFile, str]],
) -> list[CandidateFileInput]:
    return [
        CandidateFileInput(
            kind=m.kind,
            current_relpath=m.relpath,
            source_dev=m.source_dev,
            source_ino=m.source_ino,
            size=m.size,
            mtime_ns=m.mtime_ns,
            sha256=sha,
            capture_phase="source",
            source_relpath=m.relpath,
            dest_basename=m.basename,
        )
        for m, sha in hashed
    ]


def _to_import_plan_inputs(
    hashed: list[tuple[ObservedFile, str]],
    dest_by_source: dict[str, str],
) -> list[CandidateFileInput]:
    return [
        CandidateFileInput(
            kind=m.kind,
            current_relpath=m.relpath,
            source_dev=m.source_dev,
            source_ino=m.source_ino,
            size=m.size,
            mtime_ns=m.mtime_ns,
            sha256=sha,
            capture_phase="source",
            source_relpath=m.relpath,
            dest_basename=dest_by_source[m.basename],
        )
        for m, sha in hashed
    ]


def _target_exists_on_disk(movies_fd: int, folder_name: str) -> bool:
    """Return True if `Movies/<folder_name>` exists or cannot be proved absent."""
    try:
        os.lstat(folder_name, dir_fd=movies_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        return exc.errno != errno.ENOENT
    return True


def _candidate_has_captured_files(candidate: CandidateRecord) -> bool:
    return any(f.capture_phase == "captured" for f in candidate.files)


def _files_match_observed(
    candidate: CandidateRecord,
    observed: tuple[ObservedFile, ...],
) -> bool:
    recorded = {
        (f.current_relpath, f.kind, f.source_dev, f.source_ino, f.size, f.mtime_ns)
        for f in candidate.files
    }
    current = {
        (o.relpath, o.kind, o.source_dev, o.source_ino, o.size, o.mtime_ns)
        for o in observed
    }
    return recorded == current


def _reconcile_review_dirs(
    mount,
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[int, int]:
    """Verify importer-owned `review/<id>/` directories without creating new candidates."""
    active_review = [
        c
        for c in storage.list_active_candidates(location="review", database=database)
        if c.state == "review"
    ]
    if not active_review:
        return 0, 0

    observations = scan_review_directories(mount, [c.id for c in active_review])
    verified = 0
    conflicts = 0
    for cand in active_review:
        obs = observations.get(cand.id)
        if obs is None or not obs.present or not _files_match_observed(cand, obs.files):
            storage.transition_candidate_state(
                cand.id,
                expected_version=cand.version,
                new_state="conflict",
                review_reason="source_changed",
                now=now_iso,
                database=database,
            )
            conflicts += 1
        else:
            verified += 1
    return verified, conflicts


def _handle_hash_failure(
    incoming_fd: int,
    expected_dev: int,
    cand: CandidateRecord,
    group: DiscoveredGroup,
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[int, int]:
    """Restart observation if primary inode survived in-place mutation, else mark conflict."""
    primary_stat = stat_regular_file(
        incoming_fd, group.primary.basename, expected_dev=expected_dev
    )
    if (
        primary_stat is None
        or primary_stat.st_dev != group.primary.source_dev
        or primary_stat.st_ino != group.primary.source_ino
    ):
        storage.mark_candidate_conflict(
            cand.id,
            expected_version=cand.version,
            review_reason="source_changed",
            now=now_iso,
            database=database,
        )
        return 0, 1

    refreshed: list[CandidateFileInput] = []
    for member in group.members:
        st = stat_regular_file(incoming_fd, member.basename, expected_dev=expected_dev)
        if st is None:
            continue
        refreshed.append(
            CandidateFileInput(
                kind=member.kind,
                current_relpath=member.relpath,
                source_dev=st.st_dev,
                source_ino=st.st_ino,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                sha256=None,
                capture_phase="source",
                source_relpath=None,
                dest_basename=None,
            )
        )
    if not refreshed:
        storage.mark_candidate_conflict(
            cand.id,
            expected_version=cand.version,
            review_reason="source_changed",
            now=now_iso,
            database=database,
        )
        return 0, 1

    storage.update_observing_candidate(
        cand.id,
        expected_version=cand.version,
        source_relpath=group.primary.relpath,
        files=refreshed,
        reset_stable_since=now_iso,
        now=now_iso,
        database=database,
    )
    return 1, 0


def _verify_group_unchanged(
    incoming_fd: int,
    expected_dev: int,
    members: tuple[ObservedFile, ...],
) -> bool:
    """Re-stat every group member via `dir_fd` and verify its exact observed tuple."""
    for member in members:
        st = stat_regular_file(incoming_fd, member.basename, expected_dev=expected_dev)
        if st is None:
            return False
        if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != member.stat_tuple:
            return False
    return True


def _hash_and_verify_group(
    incoming_fd: int,
    expected_dev: int,
    members: tuple[ObservedFile, ...],
    *,
    on_hash_chunk: HashChunkHook | None,
) -> list[tuple[ObservedFile, str]] | None:
    """Stream SHA-256 for every member, then re-stat the whole group for consistency."""
    hashed: list[tuple[ObservedFile, str]] = []
    for member in members:
        hres = hash_observed_file(
            incoming_fd,
            member,
            expected_dev=expected_dev,
            on_chunk=on_hash_chunk,
        )
        if not hres.ok or hres.sha256 is None:
            return None
        hashed.append((member, hres.sha256))
    if not _verify_group_unchanged(incoming_fd, expected_dev, members):
        return None
    return hashed


def _plan_stable_candidate(
    cfg: MediaConfig,
    mount,
    jellyfin_client: JellyfinClient,
    cand: CandidateRecord,
    group: DiscoveredGroup,
    *,
    now_dt: datetime,
    now_iso: str,
    database: Path | None,
    on_hash_chunk: HashChunkHook | None,
) -> tuple[int, int, int, int]:
    """Hash, parse, match, re-verify, and commit either an import or review plan.

    Returns `(observing_delta, planned_imports_delta, planned_reviews_delta, conflicts_delta)`.
    """
    incoming_fd = mount.child_fds["incoming"]

    def _abort_on_mutation() -> tuple[int, int, int, int]:
        obs_d, conf_d = _handle_hash_failure(
            incoming_fd,
            mount.root_dev,
            cand,
            group,
            now_iso=now_iso,
            database=database,
        )
        return obs_d, 0, 0, conf_d

    hashed = _hash_and_verify_group(
        incoming_fd,
        mount.root_dev,
        group.members,
        on_hash_chunk=on_hash_chunk,
    )
    if hashed is None:
        return _abort_on_mutation()

    review_files = _to_review_plan_inputs(hashed)

    def _commit_review(
        reason: str,
        *,
        parsed_title: str | None = None,
        parsed_year: int | None = None,
        proposed_title: str | None = None,
        proposed_year: int | None = None,
    ) -> tuple[int, int, int, int]:
        if not _verify_group_unchanged(incoming_fd, mount.root_dev, group.members):
            return _abort_on_mutation()
        storage.commit_review_placement_plan(
            cand.id,
            expected_version=cand.version,
            review_reason=reason,
            parsed_title=parsed_title,
            parsed_year=parsed_year,
            proposed_title=proposed_title,
            proposed_year=proposed_year,
            files=review_files,
            now=now_iso,
            database=database,
        )
        return 0, 0, 1, 0

    if group.group_kind == "ambiguous_subtitle" or group.has_ambiguous_subtitle_claim:
        parsed = (
            parse_movie_filename(group.primary.basename, current_year=now_dt.year)
            if group.primary.kind == "video"
            else ParsedFilename(None, None, None)
        )
        return _commit_review(
            "ambiguous_match",
            parsed_title=parsed.title,
            parsed_year=parsed.year,
            proposed_title=parsed.title,
            proposed_year=parsed.year,
        )

    if group.group_kind == "orphan_subtitle":
        return _commit_review("no_match")

    parsed = parse_movie_filename(group.primary.basename, current_year=now_dt.year)
    if parsed.title is None:
        return _commit_review(
            "title_missing",
            parsed_year=parsed.year,
            proposed_year=parsed.year,
        )
    if parsed.year is None:
        return _commit_review(
            "year_missing",
            parsed_title=parsed.title,
            proposed_title=parsed.title,
        )

    search_result = jellyfin_client.search_movies(
        cfg, title=parsed.title, year=parsed.year
    )
    outcome = decide_jellyfin_match(parsed, search_result)
    if not outcome.matched or outcome.match is None or outcome.match.year is None:
        return _commit_review(
            outcome.review_reason or "no_match",
            parsed_title=parsed.title,
            parsed_year=parsed.year,
            proposed_title=parsed.title,
            proposed_year=parsed.year,
        )

    matched = outcome.match
    sub_names = [m.basename for m, _ in hashed if m.kind == "subtitle"]
    target_plan, naming_err = build_library_target(
        title=matched.title,
        year=matched.year,
        video_basename=group.primary.basename,
        subtitle_basenames=sub_names,
        current_year=now_dt.year,
    )
    if target_plan is None:
        return _commit_review(
            naming_err or "name_collision",
            parsed_title=parsed.title,
            parsed_year=parsed.year,
            proposed_title=parsed.title,
            proposed_year=parsed.year,
        )

    if _target_exists_on_disk(mount.child_fds["Movies"], target_plan.folder_name):
        return _commit_review(
            "name_collision",
            parsed_title=parsed.title,
            parsed_year=parsed.year,
            proposed_title=target_plan.normalized_title,
            proposed_year=target_plan.year,
        )

    if not _verify_group_unchanged(incoming_fd, mount.root_dev, group.members):
        return _abort_on_mutation()

    dest_by_source = {t.source_basename: t.dest_basename for t in target_plan.members}
    import_files = _to_import_plan_inputs(hashed, dest_by_source)
    try:
        storage.commit_import_plan(
            cand.id,
            expected_version=cand.version,
            parsed_title=parsed.title,
            parsed_year=parsed.year,
            normalized_title=target_plan.normalized_title,
            year=target_plan.year,
            target_relpath=target_plan.target_relpath,
            provider_kind=matched.provider_kind,
            provider_id=matched.provider_id,
            files=import_files,
            now=now_iso,
            database=database,
        )
    except ConflictError as exc:
        if exc.code == "name_collision":
            return _commit_review(
                "name_collision",
                parsed_title=parsed.title,
                parsed_year=parsed.year,
                proposed_title=target_plan.normalized_title,
                proposed_year=target_plan.year,
            )
        raise
    return 0, 1, 0, 0


def _index_incoming_groups(
    groups: tuple[DiscoveredGroup, ...],
) -> tuple[dict[str, ObservedFile], dict[str, DiscoveredGroup]]:
    obs_by_relpath: dict[str, ObservedFile] = {}
    group_by_relpath: dict[str, DiscoveredGroup] = {}
    for group in groups:
        for member in group.members:
            obs_by_relpath[member.relpath] = member
            group_by_relpath[member.relpath] = group
    return obs_by_relpath, group_by_relpath


def _planned_candidate_intact(
    cand: CandidateRecord,
    obs_by_relpath: dict[str, ObservedFile],
) -> bool:
    for f in cand.files:
        obs = obs_by_relpath.get(f.current_relpath)
        if obs is None or obs.kind != f.kind:
            return False
        if obs.stat_tuple != (f.source_dev, f.source_ino, f.size, f.mtime_ns):
            return False
    return True


def _reconcile_planned_incoming(
    active_incoming: tuple[CandidateRecord, ...],
    obs_by_relpath: dict[str, ObservedFile],
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[set[str], list[CandidateRecord], int]:
    """Verify planned/captured incoming rows and collect observing rows for stability checks."""
    planned_owned_relpaths: set[str] = set()
    observing_candidates: list[CandidateRecord] = []
    conflicts = 0

    for cand in active_incoming:
        if _candidate_has_captured_files(cand):
            # Owned by C2 capture/recovery; never modify in C1.
            planned_owned_relpaths.update(f.current_relpath for f in cand.files)
            continue

        if cand.state in ("staging", "queued", "blocked_space"):
            if _planned_candidate_intact(cand, obs_by_relpath):
                planned_owned_relpaths.update(f.current_relpath for f in cand.files)
            else:
                storage.mark_candidate_conflict(
                    cand.id,
                    expected_version=cand.version,
                    review_reason="source_changed",
                    cancel_unstarted_plan=(cand.state == "queued"),
                    now=now_iso,
                    database=database,
                )
                conflicts += 1
            continue

        if cand.state in ("observing", "matching"):
            observing_candidates.append(cand)

    return planned_owned_relpaths, observing_candidates, conflicts


def _observing_primary_matches(
    cand: CandidateRecord,
    group: DiscoveredGroup | None,
    planned_owned_relpaths: set[str],
) -> bool:
    if (
        group is None
        or group.primary.relpath != cand.source_relpath
        or any(r in planned_owned_relpaths for r in group.relpaths)
    ):
        return False
    old_primary = next(
        (f for f in cand.files if f.current_relpath == cand.source_relpath),
        None,
    )
    if old_primary is None or old_primary.kind != group.primary.kind:
        return False
    return (old_primary.source_dev, old_primary.source_ino) == (
        group.primary.source_dev,
        group.primary.source_ino,
    )


def _filter_surviving_observing(
    observing_candidates: list[CandidateRecord],
    group_by_relpath: dict[str, DiscoveredGroup],
    planned_owned_relpaths: set[str],
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[list[tuple[CandidateRecord, DiscoveredGroup]], int]:
    """Mark vanished, role-changed, or primary-inode-changed observing rows conflicted first."""
    surviving: list[tuple[CandidateRecord, DiscoveredGroup]] = []
    conflicts = 0
    for cand in observing_candidates:
        group = group_by_relpath.get(cand.source_relpath)
        if not _observing_primary_matches(cand, group, planned_owned_relpaths):
            storage.mark_candidate_conflict(
                cand.id,
                expected_version=cand.version,
                review_reason="source_changed",
                now=now_iso,
                database=database,
            )
            conflicts += 1
            continue
        assert group is not None
        surviving.append((cand, group))
    return surviving, conflicts


def _evaluate_observing_stability(
    surviving_observing: list[tuple[CandidateRecord, DiscoveredGroup]],
    *,
    stable_seconds: int,
    now_dt: datetime,
    now_iso: str,
    database: Path | None,
) -> tuple[set[str], list[tuple[CandidateRecord, DiscoveredGroup]], int]:
    """Reset unstable/changed observing candidates and collect groups ready to hash/plan."""
    handled_primary_relpaths: set[str] = set()
    ready_to_plan: list[tuple[CandidateRecord, DiscoveredGroup]] = []
    observing_count = 0

    for cand, group in surviving_observing:
        handled_primary_relpaths.add(group.primary.relpath)
        elapsed = (
            None
            if cand.stable_since is None
            else (now_dt - _parse_utc(cand.stable_since)).total_seconds()
        )
        needs_reset = (
            not _files_match_observed(cand, group.members)
            or elapsed is None
            or elapsed < 0
        )
        if needs_reset:
            storage.update_observing_candidate(
                cand.id,
                expected_version=cand.version,
                source_relpath=group.primary.relpath,
                files=_to_observing_inputs(group.members),
                reset_stable_since=now_iso,
                now=now_iso,
                database=database,
            )
            observing_count += 1
        elif elapsed < stable_seconds:
            observing_count += 1
        else:
            ready_to_plan.append((cand, group))

    return handled_primary_relpaths, ready_to_plan, observing_count


def _register_new_incoming_groups(
    groups: tuple[DiscoveredGroup, ...],
    handled_primary_relpaths: set[str],
    planned_owned_relpaths: set[str],
    *,
    now_iso: str,
    database: Path | None,
) -> int:
    """Create new observing candidates for newly discovered groups (never plans on scan 1)."""
    created = 0
    for group in groups:
        if group.primary.relpath in handled_primary_relpaths:
            continue
        if any(r in planned_owned_relpaths for r in group.relpaths):
            continue
        storage.create_observed_candidate(
            source_relpath=group.primary.relpath,
            files=_to_observing_inputs(group.members),
            state="observing",
            location="incoming",
            stable_since=now_iso,
            now=now_iso,
            database=database,
        )
        created += 1
    return created


def _plan_ready_candidates(
    cfg: MediaConfig,
    mount,
    jf: JellyfinClient,
    ready_to_plan: list[tuple[CandidateRecord, DiscoveredGroup]],
    *,
    now_dt: datetime,
    now_iso: str,
    database: Path | None,
    on_hash_chunk: HashChunkHook | None,
) -> tuple[int, int, int, int]:
    """Hash, match, re-verify, and commit plans for every stable candidate."""
    observing = 0
    planned_imports = 0
    planned_reviews = 0
    conflicts = 0
    for cand, group in ready_to_plan:
        obs_d, imp_d, rev_d, conf_d = _plan_stable_candidate(
            cfg,
            mount,
            jf,
            cand,
            group,
            now_dt=now_dt,
            now_iso=now_iso,
            database=database,
            on_hash_chunk=on_hash_chunk,
        )
        observing += obs_d
        planned_imports += imp_d
        planned_reviews += rev_d
        conflicts += conf_d
    return observing, planned_imports, planned_reviews, conflicts


def reconcile_once(
    *,
    config_loader: ConfigLoader = load_config,
    mount_guard_factory: MountGuardFactory = MountGuard,
    jellyfin_client: JellyfinClient | None = None,
    database: Path | None = None,
    now_fn: ClockFn | None = None,
    on_hash_chunk: HashChunkHook | None = None,
    lock: threading.Lock | None = None,
) -> ReconcileSummary:
    """Run one serialized read-only C1 discovery, stability, matching, and planning pass."""
    active_lock = _RECONCILE_LOCK if lock is None else lock
    clock = (lambda: datetime.now(UTC)) if now_fn is None else now_fn
    jf = JellyfinClient() if jellyfin_client is None else jellyfin_client

    with active_lock:
        cfg = config_loader()
        if not cfg.capacity_config_valid or cfg.stable_seconds is None:
            return ReconcileSummary(
                skipped_reason="config_invalid", capacity_state="unknown"
            )

        mount_result, mount = mount_guard_factory(cfg).open_verified()
        if not mount_result.ok or mount is None:
            return ReconcileSummary(
                skipped_reason=mount_result.reason or "mount_blocked",
                capacity_state="unknown",
            )

        with mount:
            capacity = evaluate_capacity(
                mount.free_bytes, cfg.reserve_bytes, cfg.warning_bytes
            )
            now_dt = clock()
            now_iso = _format_utc(now_dt)

            # Phase 1: verify importer-owned `review/<id>/` directories.
            review_verified, review_conflicts = _reconcile_review_dirs(
                mount, now_iso=now_iso, database=database
            )

            # Phase 2: direct scan of `incoming/` and active candidate reconciliation.
            incoming_scan = scan_incoming(mount)
            obs_by_relpath, group_by_relpath = _index_incoming_groups(
                incoming_scan.groups
            )
            active_incoming = storage.list_active_candidates(
                location="incoming", database=database
            )
            planned_owned_relpaths, observing_candidates, planned_conflicts = (
                _reconcile_planned_incoming(
                    active_incoming,
                    obs_by_relpath,
                    now_iso=now_iso,
                    database=database,
                )
            )

            # Phase 3: release vanished/changed observing rows and evaluate stability.
            surviving_observing, observing_conflicts = _filter_surviving_observing(
                observing_candidates,
                group_by_relpath,
                planned_owned_relpaths,
                now_iso=now_iso,
                database=database,
            )
            handled_primary_relpaths, ready_to_plan, stable_observing = (
                _evaluate_observing_stability(
                    surviving_observing,
                    stable_seconds=cfg.stable_seconds,
                    now_dt=now_dt,
                    now_iso=now_iso,
                    database=database,
                )
            )

            # Phase 4: register newly discovered groups as observing.
            new_observing = _register_new_incoming_groups(
                incoming_scan.groups,
                handled_primary_relpaths,
                planned_owned_relpaths,
                now_iso=now_iso,
                database=database,
            )

            # Phase 5: hash, match, re-verify, and commit plans for stable groups.
            plan_observing, planned_imports, planned_reviews, plan_conflicts = (
                _plan_ready_candidates(
                    cfg,
                    mount,
                    jf,
                    ready_to_plan,
                    now_dt=now_dt,
                    now_iso=now_iso,
                    database=database,
                    on_hash_chunk=on_hash_chunk,
                )
            )

            summary = ReconcileSummary(
                skipped_reason=None,
                capacity_state=capacity.state,
                discovered_groups=len(incoming_scan.groups),
                observing=stable_observing + new_observing + plan_observing,
                planned_imports=planned_imports,
                planned_reviews=planned_reviews,
                conflicts=review_conflicts
                + planned_conflicts
                + observing_conflicts
                + plan_conflicts,
                review_verified=review_verified,
            )
            logger.info(
                "media reconcile: capacity=%s discovered=%d observing=%d planned_imports=%d planned_reviews=%d conflicts=%d review_verified=%d",
                summary.capacity_state,
                summary.discovered_groups,
                summary.observing,
                summary.planned_imports,
                summary.planned_reviews,
                summary.conflicts,
                summary.review_verified,
            )
            return summary


def reconcile_scheduled() -> None:
    """Zero-argument synchronous scheduler target declared in `service.toml`."""
    summary = reconcile_once()
    if summary.skipped_reason is not None:
        logger.info("media reconcile skipped: reason=%s", summary.skipped_reason)
