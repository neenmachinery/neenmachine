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
    _closed: bool = field(default=False, init=False, repr=False)

    def __enter__(self) -> Self:
        return self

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

    mount_str = str(mount_point)
    if (
        mount_str == "/"
        or mount_str == "/System/Volumes"
        or mount_str.startswith("/System/Volumes/")
    ):
        return None, None, "boot_volume"

    if (
        info.get("Bootable") is True
        or info.get("SystemImage") is True
        or info.get("OSInternalMedia") is True
    ):
        return None, None, "boot_volume"

    if (
        boot_facts.volume_group_id is not None
        and isinstance(info.get("APFSVolumeGroupID"), str)
        and info["APFSVolumeGroupID"] == boot_facts.volume_group_id
    ):
        return None, None, "boot_volume"

    if target_stat.st_dev in boot_facts.boot_devs:
        return None, None, "boot_volume"

    if info.get("Locked") is True:
        return None, None, "volume_locked"

    if info.get("WritableVolume") is False or info.get("Writable") is False:
        return None, None, "volume_read_only"

    raw_uuid = info.get("VolumeUUID")
    parsed_uuid, uuid_err = parse_volume_uuid(
        raw_uuid if isinstance(raw_uuid, str) else None
    )
    if uuid_err is not None or parsed_uuid is None:
        return None, None, "volume_uuid_unavailable"
    if parsed_uuid != expected_uuid:
        return None, None, "volume_uuid_mismatch"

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
        self._disk_info_reader = (
            read_diskutil_plist if disk_info_reader is None else disk_info_reader
        )
        self._boot_facts_reader = (
            (lambda: default_boot_facts(self._disk_info_reader))
            if boot_facts_reader is None
            else boot_facts_reader
        )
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
        info = self._disk_info_reader(str(root))
        mount_stat, _mount_point, vol_err = _validate_diskutil_volume(
            info,
            expected_uuid=expected_uuid,
            root=root,
            target_stat=root_stat,
            boot_facts=boot_facts,
        )
        if vol_err is not None or mount_stat is None:
            return MountCheckResult(ok=False, reason=vol_err), None

        opened_fds: list[int] = []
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
        opened_fds.append(root_fd)

        child_fds: dict[str, int] = {}
        try:
            for name in LAYOUT_DIRS:
                try:
                    child_stat = os.lstat(name, dir_fd=root_fd)
                except FileNotFoundError:
                    _close_fds(opened_fds)
                    return MountCheckResult(ok=False, reason="layout_missing"), None
                except OSError:
                    _close_fds(opened_fds)
                    return MountCheckResult(ok=False, reason="root_inaccessible"), None
                if stat.S_ISLNK(child_stat.st_mode):
                    _close_fds(opened_fds)
                    return MountCheckResult(ok=False, reason="layout_symlink"), None
                if not stat.S_ISDIR(child_stat.st_mode):
                    _close_fds(opened_fds)
                    return (
                        MountCheckResult(ok=False, reason="layout_not_directory"),
                        None,
                    )
                if child_stat.st_dev != root_fd_stat.st_dev:
                    _close_fds(opened_fds)
                    return (
                        MountCheckResult(ok=False, reason="layout_device_mismatch"),
                        None,
                    )
                child_fd, _child_fd_stat, child_err = _open_verified_dir(
                    name,
                    expected_dev=root_fd_stat.st_dev,
                    expected_ino=child_stat.st_ino,
                    dir_fd=root_fd,
                    symlink_code="layout_symlink",
                    not_dir_code="layout_not_directory",
                    device_code="layout_device_mismatch",
                    missing_code="layout_missing",
                )
                if child_err is not None or child_fd is None:
                    _close_fds(opened_fds)
                    return MountCheckResult(ok=False, reason=child_err), None
                opened_fds.append(child_fd)
                child_fds[name] = child_fd

            free_bytes = self._free_bytes_reader(root_fd)
        except BaseException:
            _close_fds(opened_fds)
            raise

        mount = VerifiedMount(
            root_fd=root_fd,
            child_fds=child_fds,
            root_dev=root_fd_stat.st_dev,
            root_ino=root_fd_stat.st_ino,
            free_bytes=free_bytes,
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
            return MediaInitResult(ok=True, action="verified")

        # Validate parent chain (parent must already exist on the mounted target volume).
        parent = root.parent
        parent_stat, parent_err = _lstat_chain(parent, missing_code="parent_missing")
        if parent_err is not None or parent_stat is None:
            return MediaInitResult(ok=False, action="failed", error_code=parent_err)

        # Inspect root if it already exists without following symlinks.
        root_exists = False
        root_stat: os.stat_result | None = None
        try:
            root_stat = os.lstat(str(root))
        except FileNotFoundError:
            root_exists = False
        except OSError:
            return MediaInitResult(
                ok=False, action="failed", error_code="root_inaccessible"
            )
        else:
            root_exists = True
            if stat.S_ISLNK(root_stat.st_mode):
                return MediaInitResult(
                    ok=False, action="failed", error_code="root_symlink"
                )
            if not stat.S_ISDIR(root_stat.st_mode):
                return MediaInitResult(
                    ok=False, action="failed", error_code="root_not_directory"
                )

        boot_facts = self._boot_facts_reader()
        probe_target = str(root) if root_exists else str(parent)
        probe_stat = root_stat if root_exists and root_stat is not None else parent_stat
        info = self._disk_info_reader(probe_target)
        mount_stat, mount_point, vol_err = _validate_diskutil_volume(
            info,
            expected_uuid=expected_uuid,
            root=root,
            target_stat=probe_stat,
            boot_facts=boot_facts,
        )
        if vol_err is not None or mount_stat is None or mount_point is None:
            return MediaInitResult(ok=False, action="failed", error_code=vol_err)

        if root != mount_point and parent_stat.st_dev != mount_stat.st_dev:
            return MediaInitResult(
                ok=False, action="failed", error_code="device_mismatch"
            )
        if (
            root_exists
            and root_stat is not None
            and root_stat.st_dev != mount_stat.st_dev
        ):
            return MediaInitResult(
                ok=False, action="failed", error_code="device_mismatch"
            )

        created: list[str] = []
        root_fd: int | None = None
        parent_fd: int | None = None
        try:
            if root == mount_point:
                root_fd, root_fd_stat, open_err = _open_verified_dir(
                    str(root),
                    expected_dev=mount_stat.st_dev,
                    expected_ino=root_stat.st_ino if root_stat is not None else None,
                    symlink_code="root_symlink",
                    not_dir_code="root_not_directory",
                    device_code="device_mismatch",
                    missing_code="root_missing",
                )
                if open_err is not None or root_fd is None or root_fd_stat is None:
                    return MediaInitResult(
                        ok=False, action="failed", error_code=open_err
                    )
            else:
                parent_fd, _parent_fd_stat, p_err = _open_verified_dir(
                    str(parent),
                    expected_dev=mount_stat.st_dev,
                    expected_ino=parent_stat.st_ino,
                    symlink_code="root_symlink",
                    not_dir_code="root_not_directory",
                    device_code="device_mismatch",
                    missing_code="parent_missing",
                )
                if p_err is not None or parent_fd is None:
                    return MediaInitResult(ok=False, action="failed", error_code=p_err)

                if not root_exists:
                    try:
                        os.mkdir(root.name, _ROOT_MODE, dir_fd=parent_fd)
                    except FileExistsError:
                        pass
                    except OSError:
                        return MediaInitResult(
                            ok=False, action="failed", error_code="root_inaccessible"
                        )
                    else:
                        created.append(".")

                root_fd, root_fd_stat, r_err = _open_verified_dir(
                    root.name,
                    expected_dev=mount_stat.st_dev,
                    dir_fd=parent_fd,
                    symlink_code="root_symlink",
                    not_dir_code="root_not_directory",
                    device_code="device_mismatch",
                    missing_code="root_missing",
                )
                if r_err is not None or root_fd is None or root_fd_stat is None:
                    return MediaInitResult(ok=False, action="failed", error_code=r_err)

            # Refuse populated unknown layout or invalid existing children before creating anything.
            existing = os.listdir(root_fd)
            if any(name not in _LAYOUT_DIR_SET for name in existing):
                return MediaInitResult(
                    ok=False,
                    action="failed",
                    error_code="populated_unknown_layout",
                )
            for name in existing:
                try:
                    child_stat = os.lstat(name, dir_fd=root_fd)
                except OSError:
                    return MediaInitResult(
                        ok=False, action="failed", error_code="root_inaccessible"
                    )
                if stat.S_ISLNK(child_stat.st_mode):
                    return MediaInitResult(
                        ok=False, action="failed", error_code="layout_symlink"
                    )
                if not stat.S_ISDIR(child_stat.st_mode):
                    return MediaInitResult(
                        ok=False, action="failed", error_code="layout_not_directory"
                    )
                if child_stat.st_dev != root_fd_stat.st_dev:
                    return MediaInitResult(
                        ok=False, action="failed", error_code="layout_device_mismatch"
                    )

            for name in LAYOUT_DIRS:
                if name in existing:
                    continue
                try:
                    os.mkdir(name, _LAYOUT_MODES[name], dir_fd=root_fd)
                except FileExistsError:
                    pass
                except OSError:
                    return MediaInitResult(
                        ok=False, action="failed", error_code="root_inaccessible"
                    )
                else:
                    created.append(name)
        finally:
            if root_fd is not None:
                try:
                    os.close(root_fd)
                except OSError:
                    pass
            if parent_fd is not None:
                try:
                    os.close(parent_fd)
                except OSError:
                    pass

        # Final end-to-end verification pass using the exact same guard.
        final_result, final_mount = self.open_verified()
        if not final_result.ok or final_mount is None:
            return MediaInitResult(
                ok=False,
                action="failed",
                error_code=final_result.reason or "root_inaccessible",
            )
        try:
            unknown_after = _find_unknown_entries(final_mount.root_fd)
        finally:
            final_mount.close()
        if unknown_after:
            return MediaInitResult(
                ok=False,
                action="failed",
                error_code="populated_unknown_layout",
            )
        return MediaInitResult(
            ok=True,
            action="initialized" if created else "verified",
            created_dirs=tuple(created),
        )


def _find_unknown_entries(root_fd: int) -> list[str]:
    try:
        entries = os.listdir(root_fd)
    except OSError:
        return ["<unreadable>"]
    return [name for name in entries if name not in _LAYOUT_DIR_SET]
