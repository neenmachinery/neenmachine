"""Durable C3 side-effect delivery owner for Jellyfin refresh and timeline outboxes.

Consumes only pending outboxes committed atomically with completed movie imports
(`state='imported'`, `location='movies'`). Before every Jellyfin refresh attempt,
verifies the verified mount and exact destination movie tree (full member set,
file kind, inode/size/mtime, and streamed SHA-256) strictly read-only. Never moves,
deletes, copies, or reverses a committed import, and never records raw exceptions
or private metadata in SQLite or logs.
"""

from __future__ import annotations

import logging
import math
import os
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import storage
from .config import MediaConfig
from .discovery import classify_filename
from .fs import MediaFilesystem, PosixMediaFilesystem
from .jellyfin import JellyfinClient
from .model import (
    OUTBOX_ERROR_CODES,
    CandidateFileRecord,
    PendingOutboxItem,
    is_safe_library_component,
)
from .mount import MountGuard
from .timeline_client import TimelineClient

logger = logging.getLogger("nm_core.media")

INITIAL_RETRY_DELAY_SECONDS = 30.0
MAX_RETRY_DELAY_SECONDS = 3600.0
MIN_RETRY_DELAY_SECONDS = 1.0
RETRY_JITTER_RATIO = 0.2
MAX_BACKOFF_EXPONENT = 10
DEFAULT_DELIVERY_BATCH_LIMIT = 50

MountGuardFactory = Callable[[MediaConfig], MountGuard]
RandomFn = Callable[[], float]
DeliveryHook = Callable[[str, str, str], None]


@dataclass(frozen=True, slots=True)
class DestinationVerifyResult:
    """Bounded read-only destination tree verification outcome."""

    ok: bool
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class OutboxAttemptResult:
    """Bounded outcome of one single outbox delivery attempt."""

    delivered: bool
    error_code: str | None = None
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class C3Summary:
    """Metadata-only summary of one C3 outbox delivery pass."""

    attempted: int = 0
    delivered: int = 0
    retried: int = 0
    deferred: int = 0
    jellyfin_delivered: int = 0
    timeline_delivered: int = 0


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_utc(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _sanitize_error_code(code: str | None, *, fallback: str) -> str:
    if code is not None and code in OUTBOX_ERROR_CODES:
        return code
    return fallback


def _sample_unit_interval(random_fn: RandomFn | None) -> float:
    fn = random.random if random_fn is None else random_fn
    try:
        raw = float(fn())
    except Exception:  # noqa: BLE001 - deterministic fallback on faulty RNG
        return 0.5
    if not math.isfinite(raw):
        return 0.5
    return min(max(raw, 0.0), 1.0)


def compute_retry_delay_seconds(
    attempt_number: int,
    *,
    random_fn: RandomFn | None = None,
) -> float:
    """Compute a bounded, overflow-safe exponential backoff delay with jitter."""
    exponent = min(max(attempt_number - 1, 0), MAX_BACKOFF_EXPONENT)
    base = min(INITIAL_RETRY_DELAY_SECONDS * (2**exponent), MAX_RETRY_DELAY_SECONDS)
    unit = _sample_unit_interval(random_fn)
    factor = (1.0 - RETRY_JITTER_RATIO) + (2.0 * RETRY_JITTER_RATIO * unit)
    delay = round(base * factor, 6)
    return min(max(delay, MIN_RETRY_DELAY_SECONDS), MAX_RETRY_DELAY_SECONDS)


def compute_next_attempt_at(
    now_dt: datetime,
    *,
    next_attempts: int,
    random_fn: RandomFn | None = None,
) -> str:
    """Return the canonical UTC timestamp for the next bounded retry attempt."""
    delay = compute_retry_delay_seconds(next_attempts, random_fn=random_fn)
    return _format_utc(now_dt.astimezone(UTC) + timedelta(seconds=delay))


def _emit(
    on_delivery: DeliveryHook | None, stage: str, import_id: str, kind: str
) -> None:
    if on_delivery is not None:
        on_delivery(stage, import_id, kind)


def _parse_import_target(target_relpath: str) -> tuple[str, str] | None:
    parts = target_relpath.split("/")
    if len(parts) != 3 or parts[0] != "Movies":
        return None
    folder_name, video_name = parts[1], parts[2]
    if not is_safe_library_component(folder_name) or not is_safe_library_component(
        video_name
    ):
        return None
    return folder_name, video_name


def _member_matches_committed_layout(
    member: CandidateFileRecord,
    *,
    folder_name: str,
    expected_dev: int,
) -> bool:
    if (
        member.dest_basename is None
        or member.sha256 is None
        or member.source_dev != expected_dev
        or not is_safe_library_component(member.dest_basename)
    ):
        return False
    expected_rel = f"Movies/{folder_name}/{member.dest_basename}"
    if member.current_relpath != expected_rel:
        return False
    classified = classify_filename(member.dest_basename)
    return classified is not None and classified[0] == member.kind


def _validate_committed_import_members(
    item: PendingOutboxItem,
    *,
    expected_dev: int,
) -> tuple[str, tuple[CandidateFileRecord, ...]] | None:
    """Validate that durable import & candidate_files rows form an exact Movies tree."""
    cand = item.candidate
    if cand.state != "imported" or cand.location != "movies" or not cand.files:
        return None
    target = _parse_import_target(item.import_record.target_relpath)
    if target is None:
        return None
    folder_name, video_name = target

    seen_dests: set[str] = set()
    video_count = 0
    for member in cand.files:
        if not _member_matches_committed_layout(
            member, folder_name=folder_name, expected_dev=expected_dev
        ):
            return None
        assert member.dest_basename is not None
        dest_key = member.dest_basename.casefold()
        if dest_key in seen_dests:
            return None
        seen_dests.add(dest_key)
        if member.kind == "video":
            video_count += 1
            if member.dest_basename != video_name:
                return None

    if video_count != 1:
        return None
    return folder_name, cand.files


def _verify_destination_dir(
    fs: MediaFilesystem,
    movies_fd: int,
    folder_name: str,
    members: tuple[CandidateFileRecord, ...],
    *,
    expected_dev: int,
) -> bool:
    """Verify exact member set, regular files, stat identity, and streamed SHA-256."""
    try:
        dir_fd, _ = fs.open_dir_nofollow(
            movies_fd, folder_name, expected_dev=expected_dev
        )
    except OSError:
        return False
    try:
        entries = fs.list_dir(dir_fd)
        expected_names = sorted(
            m.dest_basename for m in members if m.dest_basename is not None
        )
        if entries != expected_names:
            return False
        for member in members:
            assert member.dest_basename is not None
            assert member.sha256 is not None
            ok, _reason = fs.verify_regular_file(
                dir_fd,
                member.dest_basename,
                expected_dev=member.source_dev,
                expected_ino=member.source_ino,
                expected_size=member.size,
                expected_mtime_ns=member.mtime_ns,
                expected_sha256=member.sha256,
            )
            if not ok:
                return False
        return True
    except OSError:
        return False
    finally:
        os.close(dir_fd)


def verify_import_destination(
    cfg: MediaConfig,
    item: PendingOutboxItem,
    *,
    mount_guard_factory: MountGuardFactory = MountGuard,
    fs: MediaFilesystem | None = None,
) -> DestinationVerifyResult:
    """Verify verified mount and exact destination movie tree before Jellyfin refresh."""
    active_fs: MediaFilesystem = PosixMediaFilesystem() if fs is None else fs
    mount_result, mount = mount_guard_factory(cfg).open_verified()
    if not mount_result.ok or mount is None:
        if mount is not None:
            mount.close()
        return DestinationVerifyResult(
            ok=False, error_code="destination_mount_unavailable"
        )
    with mount:
        validated = _validate_committed_import_members(
            item, expected_dev=mount.root_dev
        )
        if validated is None:
            return DestinationVerifyResult(ok=False, error_code="destination_mismatch")
        folder_name, members = validated
        if not _verify_destination_dir(
            active_fs,
            mount.child_fds["Movies"],
            folder_name,
            members,
            expected_dev=mount.root_dev,
        ):
            return DestinationVerifyResult(ok=False, error_code="destination_mismatch")
        return DestinationVerifyResult(ok=True, error_code=None)


def _deliver_jellyfin_refresh(
    cfg: MediaConfig,
    item: PendingOutboxItem,
    *,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    jellyfin_client: JellyfinClient,
    on_delivery: DeliveryHook | None,
) -> OutboxAttemptResult:
    """Verify destination tree first, then trigger duplicate-safe Jellyfin refresh."""
    verification = verify_import_destination(
        cfg, item, mount_guard_factory=mount_guard_factory, fs=fs
    )
    if not verification.ok:
        return OutboxAttemptResult(
            delivered=False,
            error_code=_sanitize_error_code(
                verification.error_code, fallback="destination_mismatch"
            ),
        )

    _emit(on_delivery, "before_remote_call", item.outbox.import_id, "jellyfin_refresh")
    try:
        result = jellyfin_client.refresh_library(cfg)
    except Exception as exc:  # noqa: BLE001 - never leak raw exception text
        logger.warning(
            "media delivery: kind=jellyfin_refresh adapter_error error_type=%s",
            type(exc).__name__,
        )
        return OutboxAttemptResult(delivered=False, error_code="delivery_error")

    if result.ok:
        _emit(
            on_delivery,
            "after_remote_accept",
            item.outbox.import_id,
            "jellyfin_refresh",
        )
        return OutboxAttemptResult(delivered=True)

    return OutboxAttemptResult(
        delivered=False,
        error_code=_sanitize_error_code(result.reason, fallback="jellyfin_http_error"),
    )


def _deliver_timeline_post(
    item: PendingOutboxItem,
    *,
    timeline_client: TimelineClient,
    on_delivery: DeliveryHook | None,
) -> OutboxAttemptResult:
    """Post one fixed PII-free line to timeline using the import ID as idempotency key."""
    _emit(on_delivery, "before_remote_call", item.outbox.import_id, "timeline_post")
    try:
        result = timeline_client.post_movie_imported(
            idempotency_key=item.outbox.import_id
        )
    except Exception as exc:  # noqa: BLE001 - never leak raw exception text
        logger.warning(
            "media delivery: kind=timeline_post adapter_error error_type=%s",
            type(exc).__name__,
        )
        return OutboxAttemptResult(delivered=False, error_code="delivery_error")

    if result.ok:
        _emit(
            on_delivery,
            "after_remote_accept",
            item.outbox.import_id,
            "timeline_post",
        )
        return OutboxAttemptResult(delivered=True, replayed=result.replayed)

    return OutboxAttemptResult(
        delivered=False,
        error_code=_sanitize_error_code(result.reason, fallback="timeline_http_error"),
    )


def _select_due_items(
    pending: tuple[PendingOutboxItem, ...],
    *,
    now_dt: datetime,
    batch_limit: int,
) -> tuple[list[PendingOutboxItem], int]:
    """Partition pending items into due (chronologically ordered, bounded) and deferred count."""
    now_utc = now_dt.astimezone(UTC)
    due_pairs: list[tuple[datetime, str, str, PendingOutboxItem]] = []
    deferred = 0
    for item in pending:
        due_at = _parse_utc(item.outbox.next_attempt_at)
        if due_at <= now_utc:
            due_pairs.append((due_at, item.outbox.import_id, item.outbox.kind, item))
        else:
            deferred += 1
    due_pairs.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    selected = [entry[3] for entry in due_pairs[:batch_limit]]
    overflow = max(0, len(due_pairs) - len(selected))
    return selected, deferred + overflow


def _dispatch_one_item(
    cfg: MediaConfig,
    item: PendingOutboxItem,
    *,
    mount_guard_factory: MountGuardFactory,
    fs: MediaFilesystem,
    jellyfin_client: JellyfinClient,
    timeline_client: TimelineClient,
    on_delivery: DeliveryHook | None,
) -> OutboxAttemptResult:
    if item.outbox.kind == "jellyfin_refresh":
        return _deliver_jellyfin_refresh(
            cfg,
            item,
            mount_guard_factory=mount_guard_factory,
            fs=fs,
            jellyfin_client=jellyfin_client,
            on_delivery=on_delivery,
        )
    if item.outbox.kind == "timeline_post":
        return _deliver_timeline_post(
            item,
            timeline_client=timeline_client,
            on_delivery=on_delivery,
        )
    return OutboxAttemptResult(delivered=False, error_code="delivery_error")


def deliver_pending_outboxes(
    cfg: MediaConfig,
    *,
    now_dt: datetime,
    mount_guard_factory: MountGuardFactory = MountGuard,
    fs: MediaFilesystem | None = None,
    jellyfin_client: JellyfinClient | None = None,
    timeline_client: TimelineClient | None = None,
    random_fn: RandomFn | None = None,
    database: Path | None = None,
    batch_limit: int = DEFAULT_DELIVERY_BATCH_LIMIT,
    on_delivery: DeliveryHook | None = None,
) -> C3Summary:
    """Deliver all due pending outboxes with independent per-kind retry bookkeeping."""
    pending = storage.list_pending_outbox_items(database=database)
    if not pending:
        return C3Summary()

    due_items, deferred = _select_due_items(
        pending, now_dt=now_dt, batch_limit=max(1, batch_limit)
    )
    if not due_items:
        return C3Summary(deferred=deferred)

    active_fs: MediaFilesystem = PosixMediaFilesystem() if fs is None else fs
    jf = JellyfinClient() if jellyfin_client is None else jellyfin_client
    tl = TimelineClient() if timeline_client is None else timeline_client
    now_iso = _format_utc(now_dt)

    delivered = 0
    retried = 0
    jellyfin_delivered = 0
    timeline_delivered = 0

    for item in due_items:
        outcome = _dispatch_one_item(
            cfg,
            item,
            mount_guard_factory=mount_guard_factory,
            fs=active_fs,
            jellyfin_client=jf,
            timeline_client=tl,
            on_delivery=on_delivery,
        )
        next_attempts = item.outbox.attempts + 1
        if outcome.delivered:
            storage.mark_outbox_delivered(
                item.outbox.import_id,
                item.outbox.kind,
                now=now_iso,
                database=database,
            )
            delivered += 1
            if item.outbox.kind == "jellyfin_refresh":
                jellyfin_delivered += 1
            elif item.outbox.kind == "timeline_post":
                timeline_delivered += 1
            logger.info(
                "media delivery: kind=%s outcome=delivered attempts=%d replayed=%s",
                item.outbox.kind,
                next_attempts,
                outcome.replayed,
            )
        else:
            error_code = _sanitize_error_code(
                outcome.error_code, fallback="delivery_error"
            )
            next_at = compute_next_attempt_at(
                now_dt, next_attempts=next_attempts, random_fn=random_fn
            )
            storage.record_outbox_retry(
                item.outbox.import_id,
                item.outbox.kind,
                next_attempt_at=next_at,
                error_code=error_code,
                database=database,
            )
            retried += 1
            logger.warning(
                "media delivery: kind=%s outcome=retry attempts=%d error_code=%s",
                item.outbox.kind,
                next_attempts,
                error_code,
            )

    return C3Summary(
        attempted=len(due_items),
        delivered=delivered,
        retried=retried,
        deferred=deferred,
        jellyfin_delivered=jellyfin_delivered,
        timeline_delivered=timeline_delivered,
    )
