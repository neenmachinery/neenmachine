"""Read-only host and backup volume encryption verification (NM-267 S5).

Verifies macOS FileVault / APFS encryption for the host data directory and the
separate backup directory without modifying system settings or emitting volume
identifiers, names, mount points, serials, UUIDs, paths, or secret values.

Fails closed on any unknown, unconfigured, same-device, locked, in-progress,
malformed, timed-out, or non-macOS condition so automatic personal capture stays
disabled unless both volumes are verified encrypted.
"""

from __future__ import annotations

import math
import os
import plistlib
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from xml.parsers.expat import ExpatError

VolumeState = Literal["encrypted", "unencrypted", "unknown"]
CapturePolicyState = Literal["enabled", "disabled", "absent", "unknown"]

PERSONAL_CAPTURE_ON_MARKER = "- Automatic personal capture is ON ("
PERSONAL_CAPTURE_OFF_MARKER = "- Automatic personal capture is OFF ("
_PRE_S5_AUTO_CAPTURE_MARKER = "are the ordinary automatic capture source"

_DISK_NODE_RE = re.compile(r"^/dev/(disk[0-9]+(?:s[0-9]+)*)$")
_CONTAINER_RE = re.compile(r"^disk[0-9]+$")
_CONVERSION_BOOL_KEYS = (
    "Locked",
    "DecryptionInProgress",
    "EncryptionInProgress",
    "CryptoMigrationOn",
)
_UNENCRYPTED_FS = frozenset({"exfat", "msdos", "fat32", "hfs", "ntfs", "udf"})
_SUBPROCESS_TIMEOUT = 10
_MAX_SUBPROCESS_BYTES = 2 * 1024 * 1024
_MAX_AGENTS_MD_BYTES = 256 * 1024
_SUBPROCESS_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}

_REASON_TEXT: dict[str, str] = {
    "encrypted": "encrypted",
    "unencrypted": "unencrypted",
    "encryption_in_progress": "unencrypted (encryption in progress)",
    "decryption_in_progress": "unencrypted (decryption in progress)",
    "unconfigured": "unknown (unconfigured)",
    "same_device": "unknown (same device as data dir)",
    "inaccessible": "unknown (inaccessible)",
    "unsupported_platform": "unknown (unsupported platform)",
    "unavailable": "unknown (unavailable)",
}


@dataclass(frozen=True, slots=True)
class VolumeEncryption:
    """Safe metadata-only encryption state for one volume (no identifiers)."""

    state: VolumeState
    reason: str

    def __post_init__(self) -> None:
        if self.state not in ("encrypted", "unencrypted", "unknown"):
            raise ValueError("invalid volume encryption state")
        if self.reason not in _REASON_TEXT:
            raise ValueError("invalid volume encryption reason")


@dataclass(frozen=True, slots=True)
class StorageEncryptionStatus:
    """Combined read-only encryption status for host data and backup volumes."""

    host: VolumeEncryption
    backup: VolumeEncryption

    @property
    def verified(self) -> bool:
        return self.host.state == "encrypted" and self.backup.state == "encrypted"

    @property
    def state(self) -> Literal["verified", "unencrypted", "unknown"]:
        if self.verified:
            return "verified"
        if self.host.state == "unencrypted" or self.backup.state == "unencrypted":
            return "unencrypted"
        return "unknown"


def format_volume_encryption(volume: VolumeEncryption) -> str:
    """Fixed human-readable encryption summary with zero volume identifiers."""
    return _REASON_TEXT[volume.reason]


def parse_df_device(stdout: str) -> str | None:
    """Extract a local `/dev/disk*` BSD device node from `df -P` output."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if len(lines) != 2:
        return None
    parts = lines[1].split(None, 5)
    if len(parts) < 6:
        return None
    node = parts[0]
    if not node.isascii() or _DISK_NODE_RE.fullmatch(node) is None:
        return None
    return node


def _classify_fdesetup_line(line: str) -> str:
    if line == "FileVault is On.":
        return "on"
    if line == "FileVault is Off." or line.startswith(
        "FileVault is Off. Deferred enablement"
    ):
        return "off"
    if line.startswith("Encryption in progress"):
        return "encryption_in_progress"
    if line.startswith("Decryption in progress"):
        return "decryption_in_progress"
    if line.startswith("Deferred enablement"):
        return "deferred"
    if line.startswith(("fdesetup: device path =", "FileVault Master Keychain")):
        return "ignore"
    return "other"


def parse_fdesetup_status(stdout: str) -> VolumeEncryption:
    """Parse `fdesetup status` output strictly, failing closed on ambiguity."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    tokens = {_classify_fdesetup_line(line) for line in lines} - {"ignore"}
    if not tokens or "other" in tokens or {"on", "off"} <= tokens:
        return VolumeEncryption("unknown", "unavailable")
    if {"encryption_in_progress", "decryption_in_progress"} <= tokens:
        return VolumeEncryption("unknown", "unavailable")
    if "decryption_in_progress" in tokens:
        return VolumeEncryption("unencrypted", "decryption_in_progress")
    if "encryption_in_progress" in tokens:
        return VolumeEncryption("unencrypted", "encryption_in_progress")
    if "off" in tokens:
        return VolumeEncryption("unencrypted", "unencrypted")
    if tokens == {"on"}:
        return VolumeEncryption("encrypted", "encrypted")
    return VolumeEncryption("unknown", "unavailable")


def _strict_bool_or_none(mapping: dict[str, Any], key: str) -> tuple[bool, bool | None]:
    if key not in mapping:
        return True, None
    value = mapping[key]
    if type(value) is bool:
        return True, value
    return False, None


def _conversion_progress_state(mapping: dict[str, Any]) -> VolumeEncryption | None:
    if "ConversionProgress" not in mapping:
        return None
    progress = mapping["ConversionProgress"]
    if type(progress) not in (int, float) or not math.isfinite(progress):
        return VolumeEncryption("unknown", "unavailable")
    if progress < 100:
        return VolumeEncryption("unencrypted", "encryption_in_progress")
    return None


def _conversion_state(mapping: dict[str, Any]) -> VolumeEncryption | None:
    flags: dict[str, bool | None] = {}
    for key in _CONVERSION_BOOL_KEYS:
        ok, value = _strict_bool_or_none(mapping, key)
        if not ok:
            return VolumeEncryption("unknown", "unavailable")
        flags[key] = value
    progress = _conversion_progress_state(mapping)
    if progress is not None and progress.state == "unknown":
        return progress
    if flags["Locked"] is True:
        return VolumeEncryption("unknown", "unavailable")
    if flags["DecryptionInProgress"] is True:
        return VolumeEncryption("unencrypted", "decryption_in_progress")
    if flags["CryptoMigrationOn"] is True or flags["EncryptionInProgress"] is True:
        return VolumeEncryption("unencrypted", "encryption_in_progress")
    return progress


def _matching_container_volumes(container: Any, disk_id: str) -> list[dict[str, Any]]:
    if not isinstance(container, dict):
        return []
    volumes = container.get("Volumes")
    if not isinstance(volumes, list):
        return []
    return [
        volume
        for volume in volumes
        if isinstance(volume, dict)
        and (volume.get("DeviceIdentifier") or volume.get("VolumeDevice")) == disk_id
    ]


def _find_apfs_volume(apfs: Any, disk_id: str) -> dict[str, Any] | None:
    if not isinstance(apfs, dict):
        return None
    containers = apfs.get("Containers")
    if not isinstance(containers, list):
        return None
    matches: list[dict[str, Any]] = []
    for container in containers:
        matches.extend(_matching_container_volumes(container, disk_id))
    return matches[0] if len(matches) == 1 else None


def _collect_bool_flags(
    sources: tuple[dict[str, Any], ...], keys: tuple[str, ...]
) -> list[bool] | None:
    values: list[bool] = []
    for source in sources:
        for key in keys:
            ok, value = _strict_bool_or_none(source, key)
            if not ok:
                return None
            if value is not None:
                values.append(value)
    return values


def _evaluate_apfs_volume(
    info: dict[str, Any], apfs: Any, disk_id: str
) -> VolumeEncryption:
    volume = _find_apfs_volume(apfs, disk_id)
    if volume is None:
        return VolumeEncryption("unknown", "unavailable")
    sources = (info, volume)
    for source in sources:
        if state := _conversion_state(source):
            return state
    fv_values = _collect_bool_flags(sources, ("FileVault",))
    enc_values = _collect_bool_flags(sources, ("Encryption", "Encrypted"))
    if fv_values is None or enc_values is None:
        return VolumeEncryption("unknown", "unavailable")
    # Require explicit FileVault=True on APFS (rejects Apple Silicon internal
    # hardware-only Encryption=True with FileVault=False, and plain APFS).
    if False in fv_values or False in enc_values:
        return VolumeEncryption("unencrypted", "unencrypted")
    if volume.get("FileVault") is True:
        return VolumeEncryption("encrypted", "encrypted")
    return VolumeEncryption("unknown", "unavailable")


def _evaluate_non_apfs_volume(info: dict[str, Any]) -> VolumeEncryption:
    if state := _conversion_state(info):
        return state
    values: dict[str, bool | None] = {}
    for key in ("FileVault", "CoreStorageEncrypted", "Encrypted", "Encryption"):
        ok, value = _strict_bool_or_none(info, key)
        if not ok:
            return VolumeEncryption("unknown", "unavailable")
        values[key] = value
    if False in values.values():
        return VolumeEncryption("unencrypted", "unencrypted")
    if values["FileVault"] is True or values["CoreStorageEncrypted"] is True:
        return VolumeEncryption("encrypted", "encrypted")
    fs_type = info.get("FilesystemType") or info.get("FileSystemType")
    if isinstance(fs_type, str) and fs_type.casefold() in _UNENCRYPTED_FS:
        return VolumeEncryption("unencrypted", "unencrypted")
    return VolumeEncryption("unknown", "unavailable")


def _is_apfs_info(info: dict[str, Any]) -> bool:
    fs_type = info.get("FilesystemType") or info.get("FileSystemType")
    return (isinstance(fs_type, str) and fs_type.casefold() == "apfs") or isinstance(
        info.get("APFSContainerReference"), str
    )


def evaluate_diskutil_encryption(
    info: Any,
    apfs: Any,
    *,
    disk_id: str,
    fdesetup: VolumeEncryption | None = None,
) -> VolumeEncryption:
    """Evaluate parsed `diskutil` plists (and `fdesetup` for internal volumes)."""
    if not isinstance(info, dict) or info.get("DeviceIdentifier") != disk_id:
        return VolumeEncryption("unknown", "unavailable")
    ok, internal = _strict_bool_or_none(info, "Internal")
    if not ok:
        return VolumeEncryption("unknown", "unavailable")
    result = (
        _evaluate_apfs_volume(info, apfs, disk_id)
        if _is_apfs_info(info)
        else _evaluate_non_apfs_volume(info)
    )
    if result.state != "encrypted":
        return result
    if internal is not False:
        if fdesetup is None:
            return VolumeEncryption("unknown", "unavailable")
        if fdesetup.state != "encrypted":
            return fdesetup
    return result


def _run_result(command: list[str]) -> tuple[int, bytes] | None:
    try:
        completed = subprocess.run(
            command,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_SUBPROCESS_TIMEOUT,
            env=_SUBPROCESS_ENV,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if len(completed.stdout) > _MAX_SUBPROCESS_BYTES:
        return None
    return completed.returncode, completed.stdout


def _run_bytes(command: list[str]) -> bytes | None:
    result = _run_result(command)
    if result is None or result[0] != 0:
        return None
    return result[1]


def _probe_fdesetup() -> VolumeEncryption:
    result = _run_result(["/usr/bin/fdesetup", "status"])
    if result is None:
        return VolumeEncryption("unknown", "unavailable")
    returncode, stdout = result
    parsed = parse_fdesetup_status(stdout.decode("utf-8", errors="replace"))
    if returncode != 0:
        # Nonzero exit can never verify encryption, but may still report
        # explicit unencrypted/in-progress state (e.g. FileVault is Off).
        return (
            parsed
            if parsed.state == "unencrypted"
            else VolumeEncryption("unknown", "unavailable")
        )
    return parsed


def _read_plist(command: list[str]) -> dict[str, Any] | None:
    raw = _run_bytes(command)
    if raw is None:
        return None
    try:
        parsed = plistlib.loads(raw)
    except plistlib.InvalidFileException, ExpatError, ValueError, TypeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _stat_directory(path: Path) -> os.stat_result | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError, ValueError:
        return None
    try:
        info = os.fstat(fd)
        return info if stat.S_ISDIR(info.st_mode) else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _probe_darwin_volume(path: Path) -> VolumeEncryption:
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return VolumeEncryption("unknown", "inaccessible")
    if not resolved.is_absolute() or not str(resolved).startswith("/"):
        return VolumeEncryption("unknown", "inaccessible")
    df_raw = _run_bytes(["/bin/df", "-P", str(resolved)])
    if df_raw is None:
        return VolumeEncryption("unknown", "unavailable")
    node = parse_df_device(df_raw.decode("utf-8", errors="replace"))
    if node is None:
        return VolumeEncryption("unknown", "unavailable")
    disk_id = node.removeprefix("/dev/")
    info = _read_plist(["/usr/sbin/diskutil", "info", "-plist", node])
    if info is None:
        return VolumeEncryption("unknown", "unavailable")
    apfs = None
    if _is_apfs_info(info):
        container = info.get("APFSContainerReference")
        if not isinstance(container, str) or not _CONTAINER_RE.fullmatch(container):
            return VolumeEncryption("unknown", "unavailable")
        apfs = _read_plist(["/usr/sbin/diskutil", "apfs", "list", "-plist", container])
    fde = _probe_fdesetup() if info.get("Internal") is not False else None
    return evaluate_diskutil_encryption(info, apfs, disk_id=disk_id, fdesetup=fde)


def _check_backup_volume(
    backup_dir: str | None, host_stat: os.stat_result | None
) -> VolumeEncryption:
    if not backup_dir or "\x00" in backup_dir:
        return VolumeEncryption("unknown", "unconfigured")
    root = Path(backup_dir)
    if not root.is_absolute():
        return VolumeEncryption("unknown", "unconfigured")
    backup_stat = _stat_directory(root)
    if backup_stat is None:
        return VolumeEncryption("unknown", "inaccessible")
    if host_stat is not None and backup_stat.st_dev == host_stat.st_dev:
        return VolumeEncryption("unknown", "same_device")
    return _probe_darwin_volume(root)


def check_storage_encryption(
    data: Path, backup_dir: str | None
) -> StorageEncryptionStatus:
    """Read-only verification that host data and backup volumes are encrypted."""
    if sys.platform != "darwin":
        unsupported = VolumeEncryption("unknown", "unsupported_platform")
        return StorageEncryptionStatus(host=unsupported, backup=unsupported)
    host_stat = _stat_directory(data)
    host = (
        _probe_darwin_volume(data)
        if host_stat is not None
        else VolumeEncryption("unknown", "inaccessible")
    )
    backup = _check_backup_volume(backup_dir, host_stat)
    return StorageEncryptionStatus(host=host, backup=backup)


def _read_regular_text(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            raw = handle.read(_MAX_AGENTS_MD_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _MAX_AGENTS_MD_BYTES:
        return None
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None


def provisioned_personal_capture_state(agents_md: Path) -> CapturePolicyState:
    """Inspect a provisioned `AGENTS.md` read-only for its personal-capture mode."""
    try:
        text = _read_regular_text(agents_md)
    except FileNotFoundError:
        return "absent"
    if text is None or "People and commitments:\n" not in text:
        return "unknown"
    section = text.split("People and commitments:\n", 1)[1].split("\n# Channels", 1)[0]
    has_off = PERSONAL_CAPTURE_OFF_MARKER in section
    has_on = (
        PERSONAL_CAPTURE_ON_MARKER in section or _PRE_S5_AUTO_CAPTURE_MARKER in section
    )
    if has_off and not has_on:
        return "disabled"
    if has_on and not has_off:
        return "enabled"
    return "unknown"
