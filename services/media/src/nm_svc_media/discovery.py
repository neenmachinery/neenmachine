"""Read-only media discovery, subtitle grouping, and no-follow streaming SHA-256.

C1 discovery has zero filesystem mutation authority: it never renames, moves,
unlinks, or creates files or directories. All reads go through verified `dir_fd`
handles with `O_NOFOLLOW`, direct-entry enumeration only, and pre/post-hash
stat verification.
"""

from __future__ import annotations

import hashlib
import os
import stat
import unicodedata
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from .model import ValidationError, validate_basename, validate_hex32_id
from .mount import VerifiedMount

VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mkv", ".mp4", ".m4v", ".avi", ".mov"})
SUBTITLE_EXTENSIONS: frozenset[str] = frozenset(
    {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"}
)
HASH_CHUNK_BYTES = 1024 * 1024

_O_OPEN_REG = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_O_OPEN_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

GroupKind = Literal["movie", "orphan_subtitle", "ambiguous_subtitle"]
HashChunkHook = Callable[[str, int], None]


@dataclass(frozen=True, slots=True)
class ObservedFile:
    """One direct regular file observed via verified `dir_fd` + `lstat`."""

    kind: Literal["video", "subtitle"]
    relpath: str
    basename: str
    stem: str
    ext: str
    source_dev: int
    source_ino: int
    size: int
    mtime_ns: int

    @property
    def stat_tuple(self) -> tuple[int, int, int, int]:
        return (self.source_dev, self.source_ino, self.size, self.mtime_ns)


@dataclass(frozen=True, slots=True)
class DiscoveredGroup:
    """Logical file group discovered in `incoming/`."""

    group_kind: GroupKind
    primary: ObservedFile
    members: tuple[ObservedFile, ...]
    has_ambiguous_subtitle_claim: bool = False

    @property
    def relpaths(self) -> frozenset[str]:
        return frozenset(member.relpath for member in self.members)


@dataclass(frozen=True, slots=True)
class IncomingScanResult:
    """Result of one read-only direct scan of `incoming/`."""

    groups: tuple[DiscoveredGroup, ...]
    ignored_count: int
    tombstoned: tuple[ObservedFile, ...] = ()
    """Files left out because they are an aborted or unresolved upload's file."""
    held: tuple[ObservedFile, ...] = ()
    """Files left out because an unresolved upload intent owns them."""
    reused: tuple[ObservedFile, ...] = ()
    """Files on a tombstoned inode whose size or mtime differ: a different file."""


@dataclass(frozen=True, slots=True)
class ReviewDirObservation:
    """Direct regular-file observation of one importer-owned `review/<id>/` directory."""

    candidate_id: str
    present: bool
    files: tuple[ObservedFile, ...] = ()
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class HashResult:
    """Outcome of streaming SHA-256 through a no-follow FD with pre/post stat checks."""

    ok: bool
    sha256: str | None = None
    reason: str | None = None
    current_stat: tuple[int, int, int, int] | None = None


def classify_filename(
    name: str,
) -> tuple[Literal["video", "subtitle"], str, str] | None:
    """Classify a direct filename into `(kind, stem, lowercase_ext)` or None if ignored."""
    if not name or name.startswith("."):
        return None
    try:
        validate_basename(name)
    except ValidationError:
        return None
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return None
    stem = name[:dot]
    ext = name[dot:].lower()
    if ext in VIDEO_EXTENSIONS:
        return "video", stem, ext
    if ext in SUBTITLE_EXTENSIONS:
        return "subtitle", stem, ext
    return None


def _norm_stem(stem: str) -> str:
    return unicodedata.normalize("NFC", stem).casefold()


def _subtitle_matches_video(video_norm_stem: str, sub_norm_stem: str) -> bool:
    return sub_norm_stem == video_norm_stem or sub_norm_stem.startswith(
        f"{video_norm_stem}."
    )


def stat_regular_file(
    dir_fd: int,
    name: str,
    *,
    expected_dev: int,
) -> os.stat_result | None:
    """`lstat` a single direct entry under `dir_fd`, returning stat only for same-device regular files."""
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if st.st_dev != expected_dev:
        return None
    return st


def _scan_direct_regular_files(
    dir_fd: int,
    *,
    relpath_prefix: str,
    expected_dev: int,
) -> tuple[list[ObservedFile], int]:
    """Enumerate direct regular supported files under `dir_fd` without recursion or following links."""
    try:
        names = sorted(os.listdir(dir_fd))
    except OSError:
        return [], 0

    observed: list[ObservedFile] = []
    ignored = 0
    for name in names:
        classified = classify_filename(name)
        if classified is None:
            ignored += 1
            continue
        st = stat_regular_file(dir_fd, name, expected_dev=expected_dev)
        if st is None:
            ignored += 1
            continue
        kind, stem, ext = classified
        observed.append(
            ObservedFile(
                kind=kind,
                relpath=f"{relpath_prefix}/{name}",
                basename=name,
                stem=stem,
                ext=ext,
                source_dev=st.st_dev,
                source_ino=st.st_ino,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
            )
        )
    return observed, ignored


def group_incoming_files(files: Sequence[ObservedFile]) -> tuple[DiscoveredGroup, ...]:
    """Group direct incoming videos with exact/`stem.` companion subtitles.

    - Subtitles matching exactly one video attach to that video's group.
    - Subtitles matching >= 2 videos become standalone `ambiguous_subtitle` groups,
      and every contesting video is flagged `has_ambiguous_subtitle_claim=True`
      so neither the contested subtitle nor the contesting videos auto-import.
    - Subtitles matching zero videos become standalone `orphan_subtitle` groups.
    """
    videos = sorted(
        (f for f in files if f.kind == "video"),
        key=lambda f: f.relpath,
    )
    subtitles = sorted(
        (f for f in files if f.kind == "subtitle"),
        key=lambda f: f.relpath,
    )

    video_norms = [(video, _norm_stem(video.stem)) for video in videos]
    claimed_subs: dict[str, list[ObservedFile]] = {v.relpath: [] for v in videos}
    contested_videos: set[str] = set()
    orphan_subs: list[ObservedFile] = []
    ambiguous_subs: list[ObservedFile] = []

    for sub in subtitles:
        sub_norm = _norm_stem(sub.stem)
        claimants = [
            video
            for video, v_norm in video_norms
            if _subtitle_matches_video(v_norm, sub_norm)
        ]
        if len(claimants) == 1:
            claimed_subs[claimants[0].relpath].append(sub)
        elif len(claimants) > 1:
            ambiguous_subs.append(sub)
            for video in claimants:
                contested_videos.add(video.relpath)
        else:
            orphan_subs.append(sub)

    groups: list[DiscoveredGroup] = []
    for video in videos:
        members = tuple(
            sorted([video, *claimed_subs[video.relpath]], key=lambda f: f.relpath)
        )
        groups.append(
            DiscoveredGroup(
                group_kind="movie",
                primary=video,
                members=members,
                has_ambiguous_subtitle_claim=video.relpath in contested_videos,
            )
        )
    for sub in ambiguous_subs:
        groups.append(
            DiscoveredGroup(
                group_kind="ambiguous_subtitle",
                primary=sub,
                members=(sub,),
                has_ambiguous_subtitle_claim=True,
            )
        )
    for sub in orphan_subs:
        groups.append(
            DiscoveredGroup(
                group_kind="orphan_subtitle",
                primary=sub,
                members=(sub,),
                has_ambiguous_subtitle_claim=False,
            )
        )

    groups.sort(key=lambda g: g.primary.relpath)
    return tuple(groups)


HeldIdentities = frozenset[tuple[int, int]]
"""`(st_dev, st_ino)` of files that an unresolved durable intent owns (browser upload handoffs)."""

TombstoneState = tuple[int, int, int | None, int | None]
"""`(st_dev, st_ino, st_size, st_mtime_ns)` of an aborted or unresolved upload file.

Size and mtime are None when only the inode is known (a hold a DB-only restore could not
resolve): that tombstone matches any file on the inode."""

TombstoneIdentities = frozenset[TombstoneState]


class _HasIdentity(Protocol):
    @property
    def source_dev(self) -> int: ...
    @property
    def source_ino(self) -> int: ...
    @property
    def size(self) -> int: ...
    @property
    def mtime_ns(self) -> int: ...


@dataclass(frozen=True, slots=True)
class Holds:
    """The durable hold view, read fresh inside a mutation gate.

    `identities` are files owned by unresolved upload intents. `tombstones` are the
    states of aborted or unresolved upload files: a file is one while its inode matches
    and (when recorded) its size and mtime too, wherever it sits. Every mutation entry
    (C1 scans, both C2 passes, the manual queue) reads one view under the reconcile lock
    and leaves held scope alone; an unreadable journal yields no view at all, and the
    caller then mutates nothing.
    """

    identities: HeldIdentities = frozenset()
    tombstones: TombstoneIdentities = frozenset()

    def _states(self, f: _HasIdentity) -> list[TombstoneState]:
        return [
            t for t in self.tombstones if (t[0], t[1]) == (f.source_dev, f.source_ino)
        ]

    def tombstoned(self, f: _HasIdentity) -> bool:
        return any(
            t[2] is None or (t[2], t[3]) == (f.size, f.mtime_ns)
            for t in self._states(f)
        )

    def held(self, f: _HasIdentity) -> bool:
        return (f.source_dev, f.source_ino) in self.identities

    def excludes(self, f: _HasIdentity) -> bool:
        return self.held(f) or self.tombstoned(f)

    def covers(self, files: Iterable[_HasIdentity]) -> bool:
        return any(self.excludes(f) for f in files)

    def superseded(self, f: _HasIdentity) -> list[TombstoneState]:
        """Recorded states of `f`'s inode that `f` (another size or mtime) replaces:
        the positive reuse event. Empty when `f` is excluded."""
        return [] if self.excludes(f) else self._states(f)


def scan_incoming(mount: VerifiedMount, *, holds: Holds) -> IncomingScanResult:
    """Read-only direct scan and grouping of `incoming/` via verified `dir_fd`.

    Every C1 scan site passes the same hold view: held files and aborted partials are
    dropped *before* grouping, wherever they sit in `incoming/`, so they can never
    join, split, or block an unrelated group by name.
    """
    incoming_fd = mount.child_fds["incoming"]
    files, ignored = _scan_direct_regular_files(
        incoming_fd,
        relpath_prefix="incoming",
        expected_dev=mount.root_dev,
    )
    visible = [f for f in files if not holds.excludes(f)]
    return IncomingScanResult(
        groups=group_incoming_files(visible),
        ignored_count=ignored + (len(files) - len(visible)),
        tombstoned=tuple(f for f in files if holds.tombstoned(f)),
        held=tuple(f for f in files if holds.held(f) and not holds.tombstoned(f)),
        reused=tuple(f for f in visible if holds.superseded(f)),
    )


def scan_review_directories(
    mount: VerifiedMount,
    owned_candidate_ids: Collection[str],
) -> dict[str, ReviewDirObservation]:
    """Read-only direct regular-file scan of importer-owned `review/<candidate_id>/` dirs.

    Never recurses into arbitrary subdirectories, ignores non-owned directories and
    direct loose files under `review/`, and never follows symlinks.
    """
    review_fd = mount.child_fds["review"]
    valid_ids: list[str] = []
    for cid in sorted(set(owned_candidate_ids)):
        try:
            valid_ids.append(validate_hex32_id(cid))
        except ValidationError:
            continue

    if not valid_ids:
        return {}

    try:
        present_entries = set(os.listdir(review_fd))
    except OSError:
        return {
            cid: ReviewDirObservation(
                candidate_id=cid, present=False, error_code="review_unreadable"
            )
            for cid in valid_ids
        }

    results: dict[str, ReviewDirObservation] = {}
    for cid in valid_ids:
        if cid not in present_entries:
            results[cid] = ReviewDirObservation(
                candidate_id=cid, present=False, error_code="review_dir_missing"
            )
            continue
        try:
            entry_stat = os.lstat(cid, dir_fd=review_fd)
        except OSError:
            results[cid] = ReviewDirObservation(
                candidate_id=cid, present=False, error_code="review_dir_unreadable"
            )
            continue
        if (
            stat.S_ISLNK(entry_stat.st_mode)
            or not stat.S_ISDIR(entry_stat.st_mode)
            or entry_stat.st_dev != mount.root_dev
        ):
            results[cid] = ReviewDirObservation(
                candidate_id=cid, present=False, error_code="review_dir_invalid"
            )
            continue

        try:
            cand_fd = os.open(cid, _O_OPEN_DIR, dir_fd=review_fd)
        except OSError:
            results[cid] = ReviewDirObservation(
                candidate_id=cid, present=False, error_code="review_dir_invalid"
            )
            continue
        try:
            fd_stat = os.fstat(cand_fd)
            if (
                not stat.S_ISDIR(fd_stat.st_mode)
                or fd_stat.st_dev != mount.root_dev
                or fd_stat.st_ino != entry_stat.st_ino
            ):
                results[cid] = ReviewDirObservation(
                    candidate_id=cid, present=False, error_code="review_dir_invalid"
                )
                continue
            files, _ignored = _scan_direct_regular_files(
                cand_fd,
                relpath_prefix=f"review/{cid}",
                expected_dev=mount.root_dev,
            )
            results[cid] = ReviewDirObservation(
                candidate_id=cid,
                present=True,
                files=tuple(sorted(files, key=lambda f: f.relpath)),
                error_code=None,
            )
        finally:
            os.close(cand_fd)

    return results


def hash_observed_file(
    dir_fd: int,
    observed: ObservedFile,
    *,
    expected_dev: int,
    chunk_size: int = HASH_CHUNK_BYTES,
    on_chunk: HashChunkHook | None = None,
) -> HashResult:
    """Stream SHA-256 through a no-follow FD and re-stat before and after hashing."""
    expected = observed.stat_tuple
    pre_lstat = stat_regular_file(dir_fd, observed.basename, expected_dev=expected_dev)
    if pre_lstat is None:
        return HashResult(ok=False, reason="source_missing_or_invalid")
    pre_tuple = (
        pre_lstat.st_dev,
        pre_lstat.st_ino,
        pre_lstat.st_size,
        pre_lstat.st_mtime_ns,
    )
    if pre_tuple != expected:
        return HashResult(
            ok=False, reason="mutated_before_open", current_stat=pre_tuple
        )

    try:
        fd = os.open(observed.basename, _O_OPEN_REG, dir_fd=dir_fd)
    except OSError:
        return HashResult(ok=False, reason="open_failed")

    try:
        st_before = os.fstat(fd)
        if not stat.S_ISREG(st_before.st_mode) or st_before.st_dev != expected_dev:
            return HashResult(ok=False, reason="not_regular_file")
        before_tuple = (
            st_before.st_dev,
            st_before.st_ino,
            st_before.st_size,
            st_before.st_mtime_ns,
        )
        if before_tuple != expected:
            return HashResult(
                ok=False, reason="mutated_before_hash", current_stat=before_tuple
            )

        digest = hashlib.sha256()
        total_read = 0
        chunk_index = 0
        while True:
            chunk = os.read(fd, chunk_size)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > observed.size:
                latest = stat_regular_file(
                    dir_fd, observed.basename, expected_dev=expected_dev
                )
                latest_tuple = (
                    (latest.st_dev, latest.st_ino, latest.st_size, latest.st_mtime_ns)
                    if latest is not None
                    else None
                )
                return HashResult(
                    ok=False,
                    reason="mutated_during_hash",
                    current_stat=latest_tuple,
                )
            digest.update(chunk)
            chunk_index += 1
            if on_chunk is not None:
                on_chunk(observed.relpath, chunk_index)

        st_after = os.fstat(fd)
        after_tuple = (
            st_after.st_dev,
            st_after.st_ino,
            st_after.st_size,
            st_after.st_mtime_ns,
        )
        if total_read != observed.size or after_tuple != expected:
            return HashResult(
                ok=False, reason="mutated_during_hash", current_stat=after_tuple
            )

        post_lstat = stat_regular_file(
            dir_fd, observed.basename, expected_dev=expected_dev
        )
        if post_lstat is None:
            return HashResult(ok=False, reason="mutated_after_hash")
        post_tuple = (
            post_lstat.st_dev,
            post_lstat.st_ino,
            post_lstat.st_size,
            post_lstat.st_mtime_ns,
        )
        if post_tuple != expected:
            return HashResult(
                ok=False, reason="mutated_after_hash", current_stat=post_tuple
            )

        return HashResult(ok=True, sha256=digest.hexdigest(), current_stat=post_tuple)
    except OSError:
        return HashResult(ok=False, reason="read_failed")
    finally:
        os.close(fd)
