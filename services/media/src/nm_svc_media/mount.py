"""Fail-closed mounted-volume verification, dir_fd guard, and safe layout initialization.

No directory creation or file access occurs before proving:
1. Valid absolute POSIX-normalized non-root path and expected VolumeUUID.
2. Mounted volume state, exact VolumeUUID, root beneath MountPoint, and non-boot volume
   from bounded `/usr/sbin/diskutil info -plist` plus device identity checks.
3. No symlink or non-directory component anywhere from `/` through the four fixed children.
4. All four fixed layout directories reside on the verified root's `st_dev`.
"""

from __future__ import annotations

import errno
import os
import plistlib
import posixpath
import stat
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Self
from xml.parsers.expat import ExpatError

from .config import MediaConfig, parse_volume_uuid

LAYOUT_DIRS: tuple[str, ...] = ("incoming", ".staging", "review", "Movies")
_LAYOUT_DIR_SET: frozenset[str] = frozenset(LAYOUT_DIRS)
_LAYOUT_MODES: dict[str, int] = {
    "incoming": 0o755,
    ".staging": 0o700,
    "review": 0o755,
    "Movies": 0o755,
}
_ROOT_MODE = 0o755

_DISKUTIL_PATH = "/usr/sbin/diskutil"
_DISKUTIL_TIMEOUT_SECONDS = 10.0
_MAX_DISKUTIL_BYTES = 2 * 1024 * 1024
_SUBPROCESS_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
_BOOT_VOLUME_FLAGS: tuple[str, ...] = ("SystemImage", "OSInternalMedia")
_READ_ONLY_FLAGS: tuple[str, ...] = ("WritableVolume", "Writable")

_O_OPEN_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

DiskInfoReader = Callable[[str], dict[str, Any] | None]
BootFactsReader = Callable[[], "BootVolumeFacts"]
FreeBytesReader = Callable[[int], int | None]


@dataclass(frozen=True, slots=True)
class BootVolumeFacts:
    """Device IDs and optional APFS group ID identifying the host boot volume."""

    boot_devs: frozenset[int]
    volume_group_id: str | None = None


@dataclass(frozen=True, slots=True)
class MountCheckResult:
    """Metadata-only mount verification result (never carries paths or volume UUIDs)."""

    ok: bool
    reason: str | None = None
    layout_verified: bool = False
    free_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class MediaInitResult:
    """Metadata-only result of `media-init` (never carries paths or volume UUIDs)."""

    ok: bool
    action: str  # "initialized" | "verified" | "failed"
    created_dirs: tuple[str, ...] = ()
    error_code: str | None = None


@dataclass(slots=True)
class VerifiedMount:
    """Open directory descriptors for a verified media root and its four fixed children."""

    root_fd: int
    child_fds: dict[str, int]
    root_dev: int
    root_ino: int
    free_bytes: int | None
    free_reader: FreeBytesReader | None = field(default=None, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    def __enter__(self) -> Self:
        return self

    def sample_free(self) -> int | None:
        """Available bytes read again now from the pinned verified root fd."""
        if self._closed:
            return None
        if self.free_reader is None:
            return self.free_bytes
        return self.free_reader(self.root_fd)

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        fds = [*self.child_fds.values(), self.root_fd]
        self.child_fds.clear()
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


def _close_fds(fds: list[int]) -> None:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def read_diskutil_plist(target_path: str) -> dict[str, Any] | None:
    """Invoke fixed `/usr/sbin/diskutil info -plist` with bounded output and timeout."""
    if sys.platform != "darwin":
        return None
    try:
        completed = subprocess.run(
            [_DISKUTIL_PATH, "info", "-plist", target_path],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_DISKUTIL_TIMEOUT_SECONDS,
            env=_SUBPROCESS_ENV,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if completed.returncode != 0 or len(completed.stdout) > _MAX_DISKUTIL_BYTES:
        return None
    try:
        parsed = plistlib.loads(completed.stdout)
    except plistlib.InvalidFileException, ExpatError, ValueError, TypeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def default_boot_facts(
    disk_info_reader: DiskInfoReader | None = None,
) -> BootVolumeFacts:
    """Collect host boot device numbers (and macOS APFS volume group ID if present)."""
    devs: set[int] = set()
    for probe_path in ("/", "/System/Volumes/Data"):
        try:
            devs.add(os.lstat(probe_path).st_dev)
        except OSError:
            pass
    group_id: str | None = None
    reader = read_diskutil_plist if disk_info_reader is None else disk_info_reader
    if sys.platform == "darwin" or disk_info_reader is not None:
        root_info = reader("/")
        if isinstance(root_info, dict):
            raw_group = root_info.get("APFSVolumeGroupID")
            if isinstance(raw_group, str) and raw_group:
                group_id = raw_group
    return BootVolumeFacts(boot_devs=frozenset(devs), volume_group_id=group_id)


_boot_facts_lock = threading.Lock()
_boot_facts: BootVolumeFacts | None = None


def process_boot_facts() -> BootVolumeFacts:
    """Host boot volume facts, read once per process (they do not change while running).

    A macOS read without the boot volume group id is a failed read: it is not kept,
    so the next call reads again.
    """
    global _boot_facts
    with _boot_facts_lock:
        if _boot_facts is not None:
            return _boot_facts
    facts = default_boot_facts()
    if sys.platform != "darwin" or facts.volume_group_id is not None:
        with _boot_facts_lock:
            _boot_facts = facts
    return facts


@dataclass(frozen=True, slots=True)
class _MountIdentity:
    """Cheap identity of a verified mount point (a remount or other drive differs).

    `read_only` is the live `statvfs` read-only bit, so a read-only remount of the
    same volume is a miss; `None` (statvfs failed) never matches.
    """

    dev: int
    ino: int
    birthtime: float | None
    read_only: bool | None

    @classmethod
    def of(cls, path: PurePosixPath, st: os.stat_result) -> _MountIdentity:
        try:
            read_only: bool | None = bool(os.statvfs(str(path)).f_flag & os.ST_RDONLY)
        except OSError:
            read_only = None
        return cls(st.st_dev, st.st_ino, getattr(st, "st_birthtime", None), read_only)


@dataclass(frozen=True, slots=True)
class _CachedVolumeInfo:
    root: PurePosixPath
    root_dev: int
    mount_point: PurePosixPath
    mount_identity: _MountIdentity
    info: dict[str, Any]


class VolumeInfoCache:
    """Last diskutil info that validated, reused while the volume identity is unchanged.

    A hit needs the same root path, the same root `st_dev`, and the same mount-point
    `st_dev`, inode, birth time, and live read-only bit. Any change (unmount, remount, other drive) is a
    miss, so diskutil runs again. A hit only skips the diskutil call: every
    validation still runs on the cached info with fresh `lstat` results.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entry: _CachedVolumeInfo | None = None

    def lookup(self, root: PurePosixPath, root_dev: int) -> dict[str, Any] | None:
        with self._lock:
            entry = self._entry
        if entry is None or entry.root != root or entry.root_dev != root_dev:
            return None
        try:
            mount_stat = os.lstat(str(entry.mount_point))
        except OSError:
            return None
        identity = _MountIdentity.of(entry.mount_point, mount_stat)
        if identity.read_only is None or identity != entry.mount_identity:
            return None
        return entry.info

    def store(
        self,
        root: PurePosixPath,
        root_dev: int,
        mount_point: PurePosixPath,
        mount_stat: os.stat_result,
        info: dict[str, Any],
    ) -> None:
        entry = _CachedVolumeInfo(
            root=root,
            root_dev=root_dev,
            mount_point=mount_point,
            mount_identity=_MountIdentity.of(mount_point, mount_stat),
            info=info,
        )
        with self._lock:
            self._entry = entry

    def clear(self) -> None:
        with self._lock:
            self._entry = None


_PROCESS_VOLUME_CACHE = VolumeInfoCache()


def default_free_bytes(fd: int) -> int | None:
    """Read available non-superuser bytes directly from an open verified directory fd."""
    try:
        st = os.fstatvfs(fd)
    except OSError:
        return None
    if st.f_bavail < 0 or st.f_frsize <= 0:
        return None
    return int(st.f_bavail) * int(st.f_frsize)


def _lstat_chain(
    path: PurePosixPath, *, missing_code: str
) -> tuple[os.stat_result | None, str | None]:
    """`lstat` every path component from `/` down to `path`; reject symlinks/non-dirs."""
    current = Path("/")
    last_stat: os.stat_result | None = None
    try:
        last_stat = os.lstat(current)
    except OSError:
        return None, "root_inaccessible"
    for part in path.parts[1:]:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return None, missing_code
        except OSError:
            return None, "root_inaccessible"
        if stat.S_ISLNK(st.st_mode):
            return None, "root_symlink"
        if not stat.S_ISDIR(st.st_mode):
            return None, "root_not_directory"
        last_stat = st
    return last_stat, None


def _normalize_mount_point(raw: Any) -> PurePosixPath | None:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    if not raw.startswith("/"):
        return None
    if raw == "/":
        return PurePosixPath("/")
    if "//" in raw or posixpath.normpath(raw) != raw:
        return None
    return PurePosixPath(raw)


@dataclass(frozen=True, slots=True)
class _InitVolumeProof:
    """Verified parent, optional existing root, and mounted target volume facts."""

    parent: PurePosixPath
    parent_stat: os.stat_result
    root_stat: os.stat_result | None
    mount_stat: os.stat_result
    mount_point: PurePosixPath


def _is_boot_volume_info(
    info: dict[str, Any],
    mount_point: PurePosixPath,
    target_dev: int,
    boot_facts: BootVolumeFacts,
) -> bool:
    mount_str = str(mount_point)
    if mount_str in {"/", "/System/Volumes"} or mount_str.startswith(
        "/System/Volumes/"
    ):
        return True
    if any(info.get(flag) is True for flag in _BOOT_VOLUME_FLAGS):
        return True
    group_id = info.get("APFSVolumeGroupID")
    if (
        boot_facts.volume_group_id is not None
        and isinstance(group_id, str)
        and group_id == boot_facts.volume_group_id
    ):
        return True
    return target_dev in boot_facts.boot_devs


def _check_diskutil_volume_flags(
    info: dict[str, Any],
    mount_point: PurePosixPath,
    target_dev: int,
    boot_facts: BootVolumeFacts,
    expected_uuid: str,
) -> str | None:
    if _is_boot_volume_info(info, mount_point, target_dev, boot_facts):
        return "boot_volume"
    if info.get("Locked") is True:
        return "volume_locked"
    if any(info.get(flag) is False for flag in _READ_ONLY_FLAGS):
        return "volume_read_only"
    raw_uuid = info.get("VolumeUUID")
    parsed_uuid, uuid_err = parse_volume_uuid(
        raw_uuid if isinstance(raw_uuid, str) else None
    )
    if uuid_err is not None or parsed_uuid is None:
        return "volume_uuid_unavailable"
    if parsed_uuid != expected_uuid:
        return "volume_uuid_mismatch"
    return None


def _validate_diskutil_volume(
    info: dict[str, Any] | None,
    *,
    expected_uuid: str,
    root: PurePosixPath,
    target_stat: os.stat_result,
    boot_facts: BootVolumeFacts,
) -> tuple[os.stat_result | None, PurePosixPath | None, str | None]:
    """Validate mounted state, non-boot volume, exact VolumeUUID, and mount device."""
    if info is None:
        return None, None, "diskutil_unavailable"
    if "Mounted" in info and info["Mounted"] is not True:
        return None, None, "volume_unmounted"

    mount_point = _normalize_mount_point(info.get("MountPoint"))
    if mount_point is None:
        return None, None, "volume_unmounted"

    flag_err = _check_diskutil_volume_flags(
        info, mount_point, target_stat.st_dev, boot_facts, expected_uuid
    )
    if flag_err is not None:
        return None, None, flag_err
    if not root.is_relative_to(mount_point):
        return None, None, "root_outside_mount"

    mount_stat, mount_err = _lstat_chain(mount_point, missing_code="volume_unmounted")
    if mount_err is not None or mount_stat is None:
        return None, None, mount_err or "volume_unmounted"
    if mount_stat.st_dev in boot_facts.boot_devs:
        return None, None, "boot_volume"
    if target_stat.st_dev != mount_stat.st_dev:
        return None, None, "device_mismatch"

    return mount_stat, mount_point, None


def _lstat_optional_dir(
    path: PurePosixPath,
) -> tuple[os.stat_result | None, str | None]:
    """Inspect an optional directory without following symlinks."""
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "root_inaccessible"
    if stat.S_ISLNK(st.st_mode):
        return None, "root_symlink"
    if not stat.S_ISDIR(st.st_mode):
        return None, "root_not_directory"
    return st, None


def _stat_layout_child(
    root_fd: int,
    name: str,
    expected_dev: int,
    *,
    missing_code: str,
) -> tuple[os.stat_result | None, str | None]:
    try:
        child_stat = os.lstat(name, dir_fd=root_fd)
    except FileNotFoundError:
        return None, missing_code
    except OSError:
        return None, "root_inaccessible"
    if stat.S_ISLNK(child_stat.st_mode):
        return None, "layout_symlink"
    if not stat.S_ISDIR(child_stat.st_mode):
        return None, "layout_not_directory"
    if child_stat.st_dev != expected_dev:
        return None, "layout_device_mismatch"
    return child_stat, None


def _open_layout_children(
    root_fd: int, expected_dev: int
) -> tuple[dict[str, int] | None, str | None]:
    child_fds: dict[str, int] = {}
    try:
        for name in LAYOUT_DIRS:
            child_stat, stat_err = _stat_layout_child(
                root_fd, name, expected_dev, missing_code="layout_missing"
            )
            if stat_err is not None or child_stat is None:
                _close_fds(list(child_fds.values()))
                return None, stat_err
            child_fd, _child_fd_stat, child_err = _open_verified_dir(
                name,
                expected_dev=expected_dev,
                expected_ino=child_stat.st_ino,
                dir_fd=root_fd,
                symlink_code="layout_symlink",
                not_dir_code="layout_not_directory",
                device_code="layout_device_mismatch",
                missing_code="layout_missing",
            )
            if child_err is not None or child_fd is None:
                _close_fds(list(child_fds.values()))
                return None, child_err
            child_fds[name] = child_fd
    except BaseException:
        _close_fds(list(child_fds.values()))
        raise
    return child_fds, None


def _open_or_create_init_root(
    root: PurePosixPath, proof: _InitVolumeProof
) -> tuple[int | None, os.stat_result | None, bool, str | None]:
    """Open the verified root directory, creating only `root` under its verified parent."""
    if root == proof.mount_point:
        root_fd, root_fd_stat, open_err = _open_verified_dir(
            str(root),
            expected_dev=proof.mount_stat.st_dev,
            expected_ino=proof.root_stat.st_ino
            if proof.root_stat is not None
            else None,
            symlink_code="root_symlink",
            not_dir_code="root_not_directory",
            device_code="device_mismatch",
            missing_code="root_missing",
        )
        return root_fd, root_fd_stat, False, open_err

    parent_fd, _parent_fd_stat, p_err = _open_verified_dir(
        str(proof.parent),
        expected_dev=proof.mount_stat.st_dev,
        expected_ino=proof.parent_stat.st_ino,
        symlink_code="root_symlink",
        not_dir_code="root_not_directory",
        device_code="device_mismatch",
        missing_code="parent_missing",
    )
    if p_err is not None or parent_fd is None:
        return None, None, False, p_err

    try:
        created_root = False
        if proof.root_stat is None:
            try:
                os.mkdir(root.name, _ROOT_MODE, dir_fd=parent_fd)
            except FileExistsError:
                pass
            except OSError:
                return None, None, False, "root_inaccessible"
            else:
                created_root = True
        root_fd, root_fd_stat, r_err = _open_verified_dir(
            root.name,
            expected_dev=proof.mount_stat.st_dev,
            dir_fd=parent_fd,
            symlink_code="root_symlink",
            not_dir_code="root_not_directory",
            device_code="device_mismatch",
            missing_code="root_missing",
        )
        return root_fd, root_fd_stat, created_root, r_err
    finally:
        _close_fds([parent_fd])


def _validate_existing_layout(
    root_fd: int, expected_dev: int
) -> tuple[frozenset[str] | None, str | None]:
    """Refuse populated unknown layouts or invalid existing children before creating dirs."""
    existing = os.listdir(root_fd)
    if any(name not in _LAYOUT_DIR_SET for name in existing):
        return None, "populated_unknown_layout"
    for name in existing:
        _child_stat, child_err = _stat_layout_child(
            root_fd, name, expected_dev, missing_code="root_inaccessible"
        )
        if child_err is not None:
            return None, child_err
    return frozenset(existing), None


def _create_missing_layout_dirs(
    root_fd: int, existing: frozenset[str]
) -> tuple[list[str], str | None]:
    """Create missing fixed layout directories under a verified root_fd."""
    created: list[str] = []
    for name in LAYOUT_DIRS:
        if name in existing:
            continue
        try:
            os.mkdir(name, _LAYOUT_MODES[name], dir_fd=root_fd)
        except FileExistsError:
            continue
        except OSError:
            return created, "root_inaccessible"
        created.append(name)
    return created, None


def _open_verified_dir(
    path_or_name: str | Path,
    *,
    expected_dev: int,
    expected_ino: int | None = None,
    dir_fd: int | None = None,
    symlink_code: str,
    not_dir_code: str,
    device_code: str,
    missing_code: str,
) -> tuple[int | None, os.stat_result | None, str | None]:
    try:
        fd = (
            os.open(path_or_name, _O_OPEN_DIR, dir_fd=dir_fd)
            if dir_fd is not None
            else os.open(path_or_name, _O_OPEN_DIR)
        )
    except FileNotFoundError:
        return None, None, missing_code
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, symlink_code
        if exc.errno == errno.ENOTDIR:
            return None, None, not_dir_code
        return None, None, "root_inaccessible"
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, None, "root_inaccessible"
    if not stat.S_ISDIR(st.st_mode):
        os.close(fd)
        return None, None, not_dir_code
    if st.st_dev != expected_dev:
        os.close(fd)
        return None, None, device_code
    if expected_ino is not None and st.st_ino != expected_ino:
        os.close(fd)
        return None, None, device_code
    return fd, st, None


class MountGuard:
    """Verifies the configured media root and opens verified directory descriptors."""

    def __init__(
        self,
        config: MediaConfig,
        *,
        disk_info_reader: DiskInfoReader | None = None,
        boot_facts_reader: BootFactsReader | None = None,
        free_bytes_reader: FreeBytesReader | None = None,
        platform_name: str | None = None,
    ) -> None:
        self._config = config
        # The real diskutil reader shares one process-wide cache, since callers build
        # a new guard per check. An injected reader gets a cache of its own guard.
        if disk_info_reader is None:
            self._disk_info_reader: DiskInfoReader = read_diskutil_plist
            self._volume_cache = _PROCESS_VOLUME_CACHE
        else:
            self._disk_info_reader = disk_info_reader
            self._volume_cache = VolumeInfoCache()
        if boot_facts_reader is not None:
            self._boot_facts_reader = boot_facts_reader
        elif disk_info_reader is None:
            self._boot_facts_reader = process_boot_facts
        else:
            self._boot_facts_reader = lambda: default_boot_facts(disk_info_reader)
        self._free_bytes_reader = (
            default_free_bytes if free_bytes_reader is None else free_bytes_reader
        )
        self._platform_name = sys.platform if platform_name is None else platform_name

    def _require_config(self) -> tuple[PurePosixPath | None, str | None, str | None]:
        if self._config.root_issues:
            return None, None, self._config.root_issues[0]
        if self._config.root is None:
            return None, None, "root_path_invalid"
        if self._config.volume_uuid is None:
            return None, None, "volume_uuid_missing"
        if (
            self._platform_name != "darwin"
            and self._disk_info_reader is read_diskutil_plist
        ):
            return None, None, "unsupported_platform"
        return self._config.root, self._config.volume_uuid, None

    def _resolve_diskutil_info(
        self, target: PurePosixPath, expected_dev: int
    ) -> dict[str, Any] | None:
        """Resolve diskutil metadata from `target` or its same-device ancestors.

        Expects `target` to have been lstat-verified on `expected_dev`. Probes
        `target` then ancestors only while each ancestor remains a non-symlink
        directory on `expected_dev`, stopping on the first non-None diskutil
        result. Bounded by path depth; `_validate_diskutil_volume` owns all
        UUID, mount containment, boot-volume, flag, and device validation.
        """
        for candidate in (target, *target.parents):
            if candidate != target:
                try:
                    st = os.lstat(str(candidate))
                except OSError:
                    return None
                if (
                    stat.S_ISLNK(st.st_mode)
                    or not stat.S_ISDIR(st.st_mode)
                    or st.st_dev != expected_dev
                ):
                    return None
            info = self._disk_info_reader(str(candidate))
            if info is not None:
                return info
        return None

    def open_verified(self) -> tuple[MountCheckResult, VerifiedMount | None]:
        """Verify config, mounted volume identity, root, and all four child directories.

        Returns `(MountCheckResult, VerifiedMount | None)`. Caller must close the
        returned `VerifiedMount` (or use it as a context manager). Never creates paths.
        """
        root, expected_uuid, cfg_err = self._require_config()
        if cfg_err is not None or root is None or expected_uuid is None:
            return MountCheckResult(ok=False, reason=cfg_err), None

        root_stat, chain_err = _lstat_chain(root, missing_code="root_missing")
        if chain_err is not None or root_stat is None:
            return MountCheckResult(ok=False, reason=chain_err), None

        boot_facts = self._boot_facts_reader()
        info = self._volume_cache.lookup(root, root_stat.st_dev)
        cached = info is not None
        if info is None:
            info = self._resolve_diskutil_info(root, root_stat.st_dev)
        mount_stat, mount_point, vol_err = _validate_diskutil_volume(
            info,
            expected_uuid=expected_uuid,
            root=root,
            target_stat=root_stat,
            boot_facts=boot_facts,
        )
        if vol_err is not None or mount_stat is None or mount_point is None:
            if cached:
                self._volume_cache.clear()
            return MountCheckResult(ok=False, reason=vol_err), None
        if not cached and info is not None:
            self._volume_cache.store(
                root, root_stat.st_dev, mount_point, mount_stat, info
            )

        root_fd, root_fd_stat, open_err = _open_verified_dir(
            str(root),
            expected_dev=mount_stat.st_dev,
            expected_ino=root_stat.st_ino,
            symlink_code="root_symlink",
            not_dir_code="root_not_directory",
            device_code="device_mismatch",
            missing_code="root_missing",
        )
        if open_err is not None or root_fd is None or root_fd_stat is None:
            return MountCheckResult(ok=False, reason=open_err), None

        child_fds: dict[str, int] = {}
        try:
            opened_children, child_err = _open_layout_children(
                root_fd, root_fd_stat.st_dev
            )
            if child_err is not None or opened_children is None:
                _close_fds([root_fd])
                return MountCheckResult(ok=False, reason=child_err), None
            child_fds = opened_children
            free_bytes = self._free_bytes_reader(root_fd)
        except BaseException:
            _close_fds([*child_fds.values(), root_fd])
            raise

        mount = VerifiedMount(
            root_fd=root_fd,
            child_fds=child_fds,
            root_dev=root_fd_stat.st_dev,
            root_ino=root_fd_stat.st_ino,
            free_bytes=free_bytes,
            free_reader=self._free_bytes_reader,
        )
        return (
            MountCheckResult(
                ok=True,
                reason=None,
                layout_verified=True,
                free_bytes=free_bytes,
            ),
            mount,
        )

    def check(self) -> MountCheckResult:
        """Run full mount/layout verification and close directory descriptors."""
        result, mount = self.open_verified()
        if mount is not None:
            mount.close()
        return result

    def _prove_init_volume(
        self, root: PurePosixPath, expected_uuid: str
    ) -> tuple[_InitVolumeProof | None, str | None]:
        """Prove mounted volume identity, non-boot target, and same-device parent/root."""
        parent = root.parent
        parent_stat, parent_err = _lstat_chain(parent, missing_code="parent_missing")
        if parent_err is not None or parent_stat is None:
            return None, parent_err

        root_stat, root_err = _lstat_optional_dir(root)
        if root_err is not None:
            return None, root_err

        boot_facts = self._boot_facts_reader()
        probe_target = root if root_stat is not None else parent
        probe_stat = root_stat if root_stat is not None else parent_stat
        info = self._resolve_diskutil_info(probe_target, probe_stat.st_dev)
        mount_stat, mount_point, vol_err = _validate_diskutil_volume(
            info,
            expected_uuid=expected_uuid,
            root=root,
            target_stat=probe_stat,
            boot_facts=boot_facts,
        )
        if vol_err is not None or mount_stat is None or mount_point is None:
            return None, vol_err

        if root != mount_point and parent_stat.st_dev != mount_stat.st_dev:
            return None, "device_mismatch"
        if root_stat is not None and root_stat.st_dev != mount_stat.st_dev:
            return None, "device_mismatch"

        return (
            _InitVolumeProof(
                parent=parent,
                parent_stat=parent_stat,
                root_stat=root_stat,
                mount_stat=mount_stat,
                mount_point=mount_point,
            ),
            None,
        )

    def _verify_final_layout(self, *, created: tuple[str, ...] = ()) -> MediaInitResult:
        """Run end-to-end MountGuard verification and refuse unknown top-level entries."""
        result, mount = self.open_verified()
        if not result.ok or mount is None:
            return MediaInitResult(
                ok=False,
                action="failed",
                error_code=result.reason or "root_inaccessible",
            )
        try:
            unknown = _find_unknown_entries(mount.root_fd)
        finally:
            mount.close()
        if unknown:
            return MediaInitResult(
                ok=False,
                action="failed",
                error_code="populated_unknown_layout",
            )
        return MediaInitResult(
            ok=True,
            action="initialized" if created else "verified",
            created_dirs=created,
        )

    def init_layout(self, *, verify_only: bool = False) -> MediaInitResult:
        """Verify or initialize the media root and four fixed layout directories.

        Uses the exact same mounted-volume UUID, non-boot, non-symlink, and
        same-device proofs as `MountGuard.check()`. Never creates ancestor
        directories above `root`, refuses populated unknown layouts, and mutates
        nothing when `verify_only=True`.
        """
        root, expected_uuid, cfg_err = self._require_config()
        if cfg_err is not None or root is None or expected_uuid is None:
            return MediaInitResult(ok=False, action="failed", error_code=cfg_err)

        if verify_only:
            return self._verify_final_layout()

        proof, proof_err = self._prove_init_volume(root, expected_uuid)
        if proof_err is not None or proof is None:
            return MediaInitResult(ok=False, action="failed", error_code=proof_err)

        root_fd, root_fd_stat, created_root, open_err = _open_or_create_init_root(
            root, proof
        )
        if open_err is not None or root_fd is None or root_fd_stat is None:
            return MediaInitResult(ok=False, action="failed", error_code=open_err)

        created: list[str] = ["."] if created_root else []
        try:
            existing, layout_err = _validate_existing_layout(
                root_fd, root_fd_stat.st_dev
            )
            if layout_err is not None or existing is None:
                return MediaInitResult(ok=False, action="failed", error_code=layout_err)
            created_children, create_err = _create_missing_layout_dirs(
                root_fd, existing
            )
            if create_err is not None:
                return MediaInitResult(ok=False, action="failed", error_code=create_err)
            created.extend(created_children)
        finally:
            _close_fds([root_fd])

        return self._verify_final_layout(created=tuple(created))


def _find_unknown_entries(root_fd: int) -> list[str]:
    try:
        entries = os.listdir(root_fd)
    except OSError:
        return ["<unreadable>"]
    return [name for name in entries if name not in _LAYOUT_DIR_SET]
