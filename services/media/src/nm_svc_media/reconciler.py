"""Serialized media reconciler combining C1 discovery/planning, C2 staged moves, and C3 outboxes.

C1 has strictly read-only filesystem access via verified `MountGuard` directory descriptors.
C2 (`importer.py`) is the single owner of staged same-volume moves, exclusive publication,
capacity enforcement, and crash recovery for durable C1 import plans and review placement plans.
C3 (`outbox.py`) delivers pending Jellyfin refresh and timeline outboxes strictly after import
commit without ever mutating media files or reversing committed imports.
"""

from __future__ import annotations

import errno
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from . import storage
from .config import CapacityState, MediaConfig, evaluate_capacity, load_config
from .discovery import (
    DiscoveredGroup,
    HashChunkHook,
    Holds,
    ObservedFile,
    hash_observed_file,
    scan_incoming,
    scan_review_directories,
)
from .fs import MediaFilesystem
from .importer import C2Summary, TransitionHook, execute_c2_plans
from .jellyfin import JellyfinClient
from .links import refresh_links
from .matching import (
    ParsedFilename,
    build_library_target,
    decide_jellyfin_match,
    parse_movie_filename,
)
from .model import CandidateFileInput, CandidateRecord, ConflictError
from .mount import MountGuard, VerifiedMount
from .outbox import C3Summary, DeliveryHook, RandomFn, deliver_pending_outboxes
from .removals import Removals, read_holds, refresh_dirty_library
from .timeline_client import TimelineClient
from .uploads import UploadAuthority

logger = logging.getLogger("nm_core.media")
_RECONCILE_LOCK = threading.Lock()
_HEARTBEAT_INTERVAL_SECONDS = 3600.0
_SUMMARY_LOG_LOCK = threading.Lock()
_last_reconcile_state: tuple[CapacityState, str | None] | None = None
_last_summary_logged_at: float | None = None

ConfigLoader = Callable[[], MediaConfig]
MountGuardFactory = Callable[[MediaConfig], MountGuard]
ClockFn = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class ReconcileSummary:
    """Metadata-only summary of one reconciler pass (no paths, titles, or secrets)."""

    skipped_reason: str | None = None
    capacity_state: CapacityState = "unknown"
    discovered_groups: int = 0
    observing: int = 0
    planned_imports: int = 0
    planned_reviews: int = 0
    imported: int = 0
    review_placed: int = 0
    blocked_space: int = 0
    conflicts: int = 0
    review_verified: int = 0
    deliveries_succeeded: int = 0
    deliveries_retried: int = 0


def _maybe_log_summary(summary: ReconcileSummary) -> ReconcileSummary:
    """Log the reconcile summary when a pass had activity, changed state, or reached the hourly heartbeat."""
    global _last_reconcile_state, _last_summary_logged_at
    state = (summary.capacity_state, summary.skipped_reason)
    has_activity = any(
        (
            summary.discovered_groups,
            summary.observing,
            summary.planned_imports,
            summary.planned_reviews,
            summary.imported,
            summary.review_placed,
            summary.blocked_space,
            summary.conflicts,
            summary.review_verified,
            summary.deliveries_succeeded,
            summary.deliveries_retried,
        )
    )
    now = time.monotonic()
    with _SUMMARY_LOG_LOCK:
        state_changed = state != _last_reconcile_state
        heartbeat_due = (
            _last_summary_logged_at is None
            or (now - _last_summary_logged_at) >= _HEARTBEAT_INTERVAL_SECONDS
        )
        _last_reconcile_state = state
        should_log = has_activity or state_changed or heartbeat_due
        if should_log:
            _last_summary_logged_at = now
    if should_log:
        logger.info(
            "media reconcile: capacity=%s discovered=%d observing=%d planned_imports=%d planned_reviews=%d imported=%d review_placed=%d blocked_space=%d conflicts=%d review_verified=%d deliveries_succeeded=%d deliveries_retried=%d",
            summary.capacity_state,
            summary.discovered_groups,
            summary.observing,
            summary.planned_imports,
            summary.planned_reviews,
            summary.imported,
            summary.review_placed,
            summary.blocked_space,
            summary.conflicts,
            summary.review_verified,
            summary.deliveries_succeeded,
            summary.deliveries_retried,
        )
    return summary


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
    holds: Holds,
    now_iso: str,
    database: Path | None,
) -> tuple[int, int]:
    """Verify importer-owned `review/<id>/` directories without creating new candidates."""
    active_review = [
        c
        for c in storage.list_active_candidates(location="review", database=database)
        if c.state == "review" and not holds.covers(c.files)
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


GroupValidationStatus = Literal["unchanged", "changed", "primary_changed"]


@dataclass(frozen=True, slots=True)
class GroupValidationResult:
    """Typed outcome of validating a hashed snapshot against a fresh `incoming/` rescan."""

    status: GroupValidationStatus
    reason: str
    current_group: DiscoveredGroup | None = None


def _parse_primary(
    group: DiscoveredGroup, *, now_dt: datetime, database: Path | None
) -> ParsedFilename:
    """Parse the primary's name; a browser upload renamed only to avoid a taken name
    parses as the name it was sent under, so the collision suffix is not its title."""
    primary = group.primary
    sent = storage.renamed_upload_name(
        primary.basename, primary.stat_tuple, database=database
    )
    return parse_movie_filename(sent or primary.basename, current_year=now_dt.year)


def _validate_current_incoming_group(
    mount: VerifiedMount,
    expected: DiscoveredGroup,
    *,
    holds: Holds,
) -> GroupValidationResult:
    """Rescan `incoming/`, resolve `expected` by primary path, and compare exact group state."""
    current_scan = scan_incoming(mount, holds=holds)
    current_group = next(
        (
            group
            for group in current_scan.groups
            if group.primary.relpath == expected.primary.relpath
        ),
        None,
    )
    if current_group is None:
        return GroupValidationResult(
            status="primary_changed",
            reason="primary_missing",
            current_group=None,
        )
    if current_group.primary.kind != expected.primary.kind or (
        current_group.primary.source_dev,
        current_group.primary.source_ino,
    ) != (
        expected.primary.source_dev,
        expected.primary.source_ino,
    ):
        return GroupValidationResult(
            status="primary_changed",
            reason="primary_identity_changed",
            current_group=None,
        )
    if current_group.group_kind != expected.group_kind:
        return GroupValidationResult(
            status="changed",
            reason="group_kind_changed",
            current_group=current_group,
        )
    if (
        current_group.has_ambiguous_subtitle_claim
        != expected.has_ambiguous_subtitle_claim
    ):
        return GroupValidationResult(
            status="changed",
            reason="ambiguity_changed",
            current_group=current_group,
        )
    expected_member_keys = sorted((m.relpath, m.kind) for m in expected.members)
    current_member_keys = sorted((m.relpath, m.kind) for m in current_group.members)
    if current_member_keys != expected_member_keys:
        return GroupValidationResult(
            status="changed",
            reason="members_changed",
            current_group=current_group,
        )
    expected_member_stats = sorted(
        (m.relpath, m.kind, m.stat_tuple) for m in expected.members
    )
    current_member_stats = sorted(
        (m.relpath, m.kind, m.stat_tuple) for m in current_group.members
    )
    if current_member_stats != expected_member_stats:
        return GroupValidationResult(
            status="changed",
            reason="member_stat_changed",
            current_group=current_group,
        )
    return GroupValidationResult(
        status="unchanged",
        reason="unchanged",
        current_group=current_group,
    )


def _restart_or_conflict_on_group_change(
    cand: CandidateRecord,
    expected_group: DiscoveredGroup,
    validation: GroupValidationResult,
    *,
    now_iso: str,
    database: Path | None,
) -> tuple[int, int, int, int]:
    """Restart observation for a surviving primary or mark conflict on primary identity change."""
    if validation.status == "primary_changed" or validation.current_group is None:
        storage.mark_candidate_conflict(
            cand.id,
            expected_version=cand.version,
            review_reason="source_changed",
            now=now_iso,
            database=database,
        )
        return 0, 0, 0, 1

    current_group = validation.current_group
    try:
        storage.update_observing_candidate(
            cand.id,
            expected_version=cand.version,
            source_relpath=current_group.primary.relpath,
            files=_to_observing_inputs(current_group.members),
            reset_stable_since=now_iso,
            now=now_iso,
            database=database,
        )
    except ConflictError as exc:
        if exc.code != "active_observation_conflict":
            raise
        retained = tuple(
            member
            for member in current_group.members
            if member.relpath in expected_group.relpaths
        )
        if not retained:
            storage.mark_candidate_conflict(
                cand.id,
                expected_version=cand.version,
                review_reason="source_changed",
                now=now_iso,
                database=database,
            )
            return 0, 0, 0, 1
        storage.update_observing_candidate(
            cand.id,
            expected_version=cand.version,
            source_relpath=current_group.primary.relpath,
            files=_to_observing_inputs(retained),
            reset_stable_since=now_iso,
            now=now_iso,
            database=database,
        )
    return 1, 0, 0, 0


def _hash_and_validate_group(
    mount: VerifiedMount,
    group: DiscoveredGroup,
    *,
    holds: Holds,
    on_hash_chunk: HashChunkHook | None,
) -> tuple[list[tuple[ObservedFile, str]] | None, GroupValidationResult]:
    """Stream SHA-256 for every member, then validate against a fresh `incoming/` rescan."""
    incoming_fd = mount.child_fds["incoming"]
    hashed: list[tuple[ObservedFile, str]] = []
    for member in group.members:
        hres = hash_observed_file(
            incoming_fd,
            member,
            expected_dev=mount.root_dev,
            on_chunk=on_hash_chunk,
        )
        if not hres.ok or hres.sha256 is None:
            return None, _validate_current_incoming_group(mount, group, holds=holds)
        hashed.append((member, hres.sha256))
    validation = _validate_current_incoming_group(mount, group, holds=holds)
    if validation.status != "unchanged":
        return None, validation
    return hashed, validation


def _plan_stable_candidate(
    cfg: MediaConfig,
    mount: VerifiedMount,
    jellyfin_client: JellyfinClient,
    cand: CandidateRecord,
    group: DiscoveredGroup,
    *,
    holds: Holds,
    now_dt: datetime,
    now_iso: str,
    database: Path | None,
    on_hash_chunk: HashChunkHook | None,
) -> tuple[int, int, int, int]:
    """Hash, parse, match, validate current group via rescan, and commit a plan.

    Returns `(observing_delta, planned_imports_delta, planned_reviews_delta, conflicts_delta)`.
    """
    hashed, hash_validation = _hash_and_validate_group(
        mount,
        group,
        holds=holds,
        on_hash_chunk=on_hash_chunk,
    )
    if hashed is None:
        return _restart_or_conflict_on_group_change(
            cand,
            group,
            hash_validation,
            now_iso=now_iso,
            database=database,
        )

    review_files = _to_review_plan_inputs(hashed)

    def _commit_review(
        reason: str,
        *,
        parsed_title: str | None = None,
        parsed_year: int | None = None,
        proposed_title: str | None = None,
        proposed_year: int | None = None,
    ) -> tuple[int, int, int, int]:
        validation = _validate_current_incoming_group(mount, group, holds=holds)
        if validation.status != "unchanged":
            return _restart_or_conflict_on_group_change(
                cand,
                group,
                validation,
                now_iso=now_iso,
                database=database,
            )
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
            _parse_primary(group, now_dt=now_dt, database=database)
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

    parsed = _parse_primary(group, now_dt=now_dt, database=database)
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

    dest_by_source = {t.source_basename: t.dest_basename for t in target_plan.members}
    import_files = _to_import_plan_inputs(hashed, dest_by_source)
    validation = _validate_current_incoming_group(mount, group, holds=holds)
    if validation.status != "unchanged":
        return _restart_or_conflict_on_group_change(
            cand,
            group,
            validation,
            now_iso=now_iso,
            database=database,
        )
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
    planned_owned_relpaths: set[str] = storage.list_active_staging_incoming_relpaths(
        database=database
    )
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
                    cancel_unstarted_plan=(cand.state in ("queued", "blocked_space")),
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
        try:
            storage.create_observed_candidate(
                source_relpath=group.primary.relpath,
                files=_to_observing_inputs(group.members),
                state="observing",
                location="incoming",
                stable_since=now_iso,
                now=now_iso,
                database=database,
            )
        except ConflictError as exc:
            # One group whose path another active row owns never stops the pass.
            logger.warning("media: observe_skipped code=%s", exc.code)
            continue
        created += 1
    return created


def _plan_ready_candidates(
    cfg: MediaConfig,
    mount,
    jf: JellyfinClient,
    ready_to_plan: list[tuple[CandidateRecord, DiscoveredGroup]],
    *,
    holds: Holds,
    now_dt: datetime,
    now_iso: str,
    database: Path | None,
    on_hash_chunk: HashChunkHook | None,
) -> tuple[int, int, int, int, list[str]]:
    """Hash, match, re-verify, and commit plans for every stable candidate."""
    observing = 0
    planned_imports = 0
    planned_reviews = 0
    conflicts = 0
    newly_planned_ids: list[str] = []
    for cand, group in ready_to_plan:
        obs_d, imp_d, rev_d, conf_d = _plan_stable_candidate(
            cfg,
            mount,
            jf,
            cand,
            group,
            holds=holds,
            now_dt=now_dt,
            now_iso=now_iso,
            database=database,
            on_hash_chunk=on_hash_chunk,
        )
        observing += obs_d
        planned_imports += imp_d
        planned_reviews += rev_d
        conflicts += conf_d
        if imp_d > 0 or rev_d > 0:
            newly_planned_ids.append(cand.id)
    return observing, planned_imports, planned_reviews, conflicts, newly_planned_ids


def _run_outbox_delivery(
    cfg: MediaConfig,
    *,
    enabled: bool,
    now_dt: datetime,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem | None,
    jellyfin_client: JellyfinClient,
    timeline_client: TimelineClient | None,
    random_fn: RandomFn | None,
    database: Path | None,
    on_delivery: DeliveryHook | None,
) -> C3Summary:
    if not enabled:
        return C3Summary()
    return deliver_pending_outboxes(
        cfg,
        now_dt=now_dt,
        mount_guard_factory=mount_guard_factory,
        fs=fs,
        jellyfin_client=jellyfin_client,
        timeline_client=timeline_client,
        random_fn=random_fn,
        database=database,
        on_delivery=on_delivery,
    )


def reconcile_once(
    *,
    config_loader: ConfigLoader = load_config,
    mount_guard_factory: MountGuardFactory = MountGuard,
    jellyfin_client: JellyfinClient | None = None,
    timeline_client: TimelineClient | None = None,
    fs: MediaFilesystem | None = None,
    database: Path | None = None,
    now_fn: ClockFn | None = None,
    random_fn: RandomFn | None = None,
    on_hash_chunk: HashChunkHook | None = None,
    on_transition: TransitionHook | None = None,
    on_delivery: DeliveryHook | None = None,
    execute_plans: bool = True,
    deliver_outboxes: bool = True,
    lock: threading.Lock | None = None,
) -> ReconcileSummary:
    """Run one serialized media reconciler pass (C2 recovery/moves + C1 discovery/planning + C3 delivery)."""
    active_lock = _RECONCILE_LOCK if lock is None else lock
    clock = (lambda: datetime.now(UTC)) if now_fn is None else now_fn
    jf = JellyfinClient() if jellyfin_client is None else jellyfin_client

    with active_lock:
        cfg = config_loader()
        if not cfg.capacity_config_valid or cfg.stable_seconds is None:
            return _maybe_log_summary(
                ReconcileSummary(
                    skipped_reason="config_invalid", capacity_state="unknown"
                )
            )

        now_dt = clock()
        now_iso = _format_utc(now_dt)

        # Phase 0a: drive unfinished removals inside the gate (rows read inside it),
        # then read the removal hold view.
        Removals(
            config_loader=lambda: cfg,
            mount_guard_factory=mount_guard_factory,
            database=database,
            reconcile=active_lock,
            fs=fs,
            now_fn=lambda: now_dt,
        ).replay_pass()
        holds = read_holds(database=database)

        # Phase 0: recover and execute any already-durable C2 plans before scanning
        # incoming/review. Without a hold view no plan runs (fail closed); a plan whose
        # members are held is left alone.
        c2_pre = (
            execute_c2_plans(
                cfg,
                mount_guard_factory=mount_guard_factory,
                fs=fs,
                now_iso=now_iso,
                database=database,
                on_transition=on_transition,
                holds=holds,
            )
            if execute_plans and holds is not None
            else C2Summary()
        )
        if c2_pre.mount_blocked:
            c3_blocked = _run_outbox_delivery(
                cfg,
                enabled=deliver_outboxes,
                now_dt=now_dt,
                mount_guard_factory=mount_guard_factory,
                fs=fs,
                jellyfin_client=jf,
                timeline_client=timeline_client,
                random_fn=random_fn,
                database=database,
                on_delivery=on_delivery,
            )
            return _maybe_log_summary(
                ReconcileSummary(
                    skipped_reason=c2_pre.mount_reason or "mount_blocked",
                    capacity_state="unknown",
                    imported=c2_pre.imported,
                    review_placed=c2_pre.review_placed,
                    blocked_space=c2_pre.blocked_space,
                    conflicts=c2_pre.conflicts,
                    deliveries_succeeded=c3_blocked.delivered,
                    deliveries_retried=c3_blocked.retried,
                )
            )

        mount_result, mount = mount_guard_factory(cfg).open_verified()
        if not mount_result.ok or mount is None:
            c3_unmounted = _run_outbox_delivery(
                cfg,
                enabled=deliver_outboxes,
                now_dt=now_dt,
                mount_guard_factory=mount_guard_factory,
                fs=fs,
                jellyfin_client=jf,
                timeline_client=timeline_client,
                random_fn=random_fn,
                database=database,
                on_delivery=on_delivery,
            )
            return _maybe_log_summary(
                ReconcileSummary(
                    skipped_reason=mount_result.reason or "mount_blocked",
                    capacity_state="unknown",
                    imported=c2_pre.imported,
                    review_placed=c2_pre.review_placed,
                    blocked_space=c2_pre.blocked_space,
                    conflicts=c2_pre.conflicts,
                    deliveries_succeeded=c3_unmounted.delivered,
                    deliveries_retried=c3_unmounted.retried,
                )
            )

        with mount:
            capacity = evaluate_capacity(
                mount.free_bytes, cfg.reserve_bytes, cfg.warning_bytes
            )

            if holds is None:
                # Intake scope cannot be established: no C1 mutations this pass.
                return _maybe_log_summary(
                    ReconcileSummary(
                        skipped_reason="removal_holds_unavailable",
                        capacity_state=capacity.state,
                    )
                )

            # Phase 1: verify importer-owned `review/<id>/` directories.
            review_verified, review_conflicts = _reconcile_review_dirs(
                mount, holds=holds, now_iso=now_iso, database=database
            )

            # Phase 2: direct scan of `incoming/` and active candidate reconciliation.
            # Candidates with a held member are not revalidated, released, or planned.
            incoming_scan = scan_incoming(mount, holds=holds)
            obs_by_relpath, group_by_relpath = _index_incoming_groups(
                incoming_scan.groups
            )
            active_incoming: list[CandidateRecord] = []
            held_relpaths: set[str] = set()
            for c in storage.list_active_candidates(
                location="incoming", database=database
            ):
                if holds.covers(c.files):
                    # A held path stays held, whatever a user puts there later.
                    held_relpaths.update(f.current_relpath for f in c.files)
                else:
                    active_incoming.append(c)
            planned_owned_relpaths, observing_candidates, planned_conflicts = (
                _reconcile_planned_incoming(
                    active_incoming,
                    obs_by_relpath,
                    now_iso=now_iso,
                    database=database,
                )
            )
            planned_owned_relpaths |= held_relpaths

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
            (
                plan_observing,
                planned_imports,
                planned_reviews,
                plan_conflicts,
                newly_planned_ids,
            ) = _plan_ready_candidates(
                cfg,
                mount,
                jf,
                ready_to_plan,
                holds=holds,
                now_dt=now_dt,
                now_iso=now_iso,
                database=database,
                on_hash_chunk=on_hash_chunk,
            )

        # Phase 6: execute newly committed durable C1 plans via C2 (with fresh MountGuard/
        # capacity), under a hold view read again inside the gate.
        post_holds = (
            read_holds(database=database)
            if execute_plans and newly_planned_ids
            else None
        )
        c2_post = (
            execute_c2_plans(
                cfg,
                mount_guard_factory=mount_guard_factory,
                fs=fs,
                now_iso=now_iso,
                database=database,
                on_transition=on_transition,
                only_candidate_ids=newly_planned_ids,
                holds=post_holds,
            )
            if post_holds is not None
            else C2Summary()
        )

        # Phase 7: deliver due pending C3 outboxes strictly after import commits.
        c3 = _run_outbox_delivery(
            cfg,
            enabled=deliver_outboxes,
            now_dt=now_dt,
            mount_guard_factory=mount_guard_factory,
            fs=fs,
            jellyfin_client=jf,
            timeline_client=timeline_client,
            random_fn=random_fn,
            database=database,
            on_delivery=on_delivery,
        )

        return _maybe_log_summary(
            ReconcileSummary(
                skipped_reason=(
                    (c2_post.mount_reason or "mount_blocked")
                    if c2_post.mount_blocked
                    else None
                ),
                capacity_state=capacity.state,
                discovered_groups=len(incoming_scan.groups),
                observing=stable_observing + new_observing + plan_observing,
                planned_imports=planned_imports,
                planned_reviews=planned_reviews,
                imported=c2_pre.imported + c2_post.imported,
                review_placed=c2_pre.review_placed + c2_post.review_placed,
                blocked_space=c2_pre.blocked_space + c2_post.blocked_space,
                conflicts=(
                    c2_pre.conflicts
                    + review_conflicts
                    + planned_conflicts
                    + observing_conflicts
                    + plan_conflicts
                    + c2_post.conflicts
                ),
                review_verified=review_verified,
                deliveries_succeeded=c3.delivered,
                deliveries_retried=c3.retried,
            )
        )


def reconcile_scheduled() -> None:
    """Zero-argument synchronous scheduler target declared in `service.toml`."""
    summary = reconcile_once()
    if summary.skipped_reason is not None:
        logger.info("media reconcile skipped: reason=%s", summary.skipped_reason)
    # Outside the reconcile lock: inert upload partials, then native item links
    # (bounded network lookups). Neither ever breaks reconciliation.
    cfg = load_config()
    try:
        UploadAuthority(
            config_loader=load_config, mount_guard_factory=MountGuard, database=None
        ).sweep()
    except Exception as exc:  # noqa: BLE001
        logger.warning("media: upload_sweep_failed error_type=%s", type(exc).__name__)
    try:
        refresh_links(cfg, JellyfinClient())
    except Exception as exc:  # noqa: BLE001
        logger.warning("media: link_refresh_failed error_type=%s", type(exc).__name__)
    # Post-delete library refresh: one due dirty generation, outside the lock.
    try:
        refresh_dirty_library(cfg, JellyfinClient())
    except Exception as exc:  # noqa: BLE001 - never breaks reconciliation
        logger.warning(
            "media: library_refresh_failed error_type=%s", type(exc).__name__
        )
