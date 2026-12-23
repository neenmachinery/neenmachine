"""Read-only platform doctor seam for the `media` service and Jellyfin host metadata.

Invokes `python -I -m nm_svc_media.doctor_cli` as a bounded subprocess so
`nm_platform` never imports any `nm_svc_*` package while `services/media`
remains the single owner of config validation, `MountGuard`, overflow-safe
capacity thresholds, and loopback Jellyfin reachability.

Also inspects noninteractive Jellyfin app/LaunchAgent metadata without calling
`osascript`, touching System Settings, or triggering TCC prompts. Noninteractive
metadata is strictly informational and never claims to prove login restart.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError

from .media_init import (
    _cleanup_process,
    _drain_helper_pipes,
    _parse_strict_json_line,
)

_HELPER_MODULE = "nm_svc_media.doctor_cli"
_SCHEMA_VERSION = 1
_HELPER_TIMEOUT_SECONDS = 20.0
_LAUNCHCTL_TIMEOUT_SECONDS = 5.0
_MAX_PLIST_BYTES = 256 * 1024

JELLYFIN_APP_BUNDLE = Path("/Applications/Jellyfin.app")
JELLYFIN_LAUNCH_AGENT_LABEL = "org.jellyfin.server"

_ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "LC_ALL",
        "NM_MEDIA_ROOT",
        "NM_MEDIA_VOLUME_UUID",
        "NM_MEDIA_RESERVE_BYTES",
        "NM_MEDIA_WARNING_BYTES",
        "NM_MEDIA_STABLE_SECONDS",
        "NM_JELLYFIN_API_ORIGIN",
        "NM_JELLYFIN_WEB_URL",
        "JELLYFIN_API_KEY",
    }
)

ALLOWED_CONFIG_ISSUES: frozenset[str] = frozenset(
    {
        "root_path_invalid",
        "volume_uuid_missing",
        "volume_uuid_invalid",
        "reserve_bytes_invalid",
        "warning_bytes_invalid",
        "stable_seconds_invalid",
        "jellyfin_api_origin_invalid",
        "jellyfin_web_url_missing",
        "jellyfin_web_url_invalid",
        "jellyfin_api_key_missing",
        "jellyfin_api_key_invalid",
    }
)

ALLOWED_MOUNT_REASONS: frozenset[str] = frozenset(
    {
        "root_path_invalid",
        "volume_uuid_missing",
        "volume_uuid_invalid",
        "unsupported_platform",
        "root_missing",
        "root_symlink",
        "root_not_directory",
        "root_inaccessible",
        "diskutil_unavailable",
        "volume_unmounted",
        "boot_volume",
        "volume_locked",
        "volume_read_only",
        "volume_uuid_unavailable",
        "volume_uuid_mismatch",
        "root_outside_mount",
        "device_mismatch",
        "layout_missing",
        "layout_symlink",
        "layout_not_directory",
        "layout_device_mismatch",
    }
)

ALLOWED_CAPACITY_STATES: frozenset[str] = frozenset(
    {"ready", "warning", "blocked", "unknown"}
)
ALLOWED_CAPACITY_REASONS: frozenset[str] = frozenset(
    {"below_warning", "below_reserve", "capacity_unknown"}
)
ALLOWED_JELLYFIN_STATES: frozenset[str] = frozenset(
    {"reachable", "unreachable", "auth_failed", "unconfigured", "misconfigured"}
)
ALLOWED_JELLYFIN_REASONS: frozenset[str] = frozenset(
    {
        "jellyfin_api_origin_invalid",
        "jellyfin_api_key_missing",
        "jellyfin_api_key_invalid",
        "jellyfin_timeout",
        "jellyfin_unreachable",
        "jellyfin_auth_failed",
        "jellyfin_redirect_rejected",
        "jellyfin_http_error",
    }
)

_LAUNCHCTL_STATE_RE = re.compile(r"^\tstate = (.+)$", re.MULTILINE)
_LAUNCHCTL_STATE_MAP: dict[str, str] = {
    "running": "running",
    "waiting": "waiting",
    "spawn scheduled": "spawn_scheduled",
}

ReportFn = Callable[[str, bool, str, str], None]


@dataclass(frozen=True, slots=True)
class MediaDoctorOutcome:
    """Validated metadata-only media diagnostic outcome from `services/media`."""

    config_ok: bool
    config_issues: tuple[str, ...]
    root_ok: bool
    root_reason: str | None
    capacity_state: str
    capacity_reason: str | None
    free_bytes: int | None
    reserve_bytes: int | None
    warning_bytes: int | None
    headroom_bytes: int | None
    jellyfin_state: str
    jellyfin_reason: str | None


@dataclass(frozen=True, slots=True)
class JellyfinHostMetadata:
    """Noninteractive metadata-only Jellyfin host facts (never proves login restart)."""

    app_state: str
    plist_summary: str
    job_state: str

    def lines(self) -> tuple[str, str]:
        return (
            f"media jellyfin app: {self.app_state} (informational)",
            (
                f"media jellyfin launchd: {self.plist_summary} job={self.job_state} "
                "(informational; metadata only, does not prove login restart)"
            ),
        )


def _helper_command() -> list[str]:
    return [sys.executable, "-I", "-m", _HELPER_MODULE]


def _helper_env(environ: Mapping[str, str]) -> dict[str, str]:
    filtered = {k: v for k, v in environ.items() if k in _ALLOWED_ENV_KEYS}
    filtered.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    filtered.setdefault("LC_ALL", "C")
    return filtered


def _is_nonneg_int_or_none(value: object) -> bool:
    return value is None or (type(value) is int and value >= 0)


def _validate_config_section(section: object) -> tuple[bool, tuple[str, ...]] | None:
    if type(section) is not dict or section.keys() != {"ok", "issues"}:
        return None
    ok = section["ok"]
    issues = section["issues"]
    if type(ok) is not bool or type(issues) is not list:
        return None
    if any(
        type(code) is not str or code not in ALLOWED_CONFIG_ISSUES for code in issues
    ):
        return None
    if ok and issues:
        return None
    if not ok and not issues:
        return None
    return ok, tuple(issues)


def _validate_root_section(section: object) -> tuple[bool, str | None] | None:
    if type(section) is not dict or section.keys() != {
        "ok",
        "layout_verified",
        "reason",
    }:
        return None
    ok = section["ok"]
    layout_verified = section["layout_verified"]
    reason = section["reason"]
    if type(ok) is not bool or type(layout_verified) is not bool:
        return None
    if ok:
        if not layout_verified or reason is not None:
            return None
        return True, None
    if type(reason) is not str or reason not in ALLOWED_MOUNT_REASONS:
        return None
    return False, reason


def _validate_capacity_section(
    section: object,
) -> tuple[str, str | None, int | None, int | None, int | None, int | None] | None:
    expected = {
        "state",
        "reason",
        "free_bytes",
        "reserve_bytes",
        "warning_bytes",
        "headroom_bytes",
    }
    if type(section) is not dict or section.keys() != expected:
        return None
    state = section["state"]
    reason = section["reason"]
    free = section["free_bytes"]
    reserve = section["reserve_bytes"]
    warning = section["warning_bytes"]
    headroom = section["headroom_bytes"]
    if type(state) is not str or state not in ALLOWED_CAPACITY_STATES:
        return None
    if not all(_is_nonneg_int_or_none(v) for v in (free, reserve, warning, headroom)):
        return None
    if reason is not None and (
        type(reason) is not str or reason not in ALLOWED_CAPACITY_REASONS
    ):
        return None
    if not _capacity_invariants_hold(state, reason, free, reserve, warning, headroom):
        return None
    return state, reason, free, reserve, warning, headroom


def _capacity_invariants_hold(
    state: str,
    reason: str | None,
    free: int | None,
    reserve: int | None,
    warning: int | None,
    headroom: int | None,
) -> bool:
    if state == "ready":
        return reason is None and all(
            v is not None for v in (free, reserve, warning, headroom)
        )
    if state == "warning":
        return reason == "below_warning" and all(
            v is not None for v in (free, reserve, warning, headroom)
        )
    if state == "blocked":
        return reason == "below_reserve" and all(
            v is not None for v in (free, reserve, warning)
        )
    return reason == "capacity_unknown"


def _validate_jellyfin_section(section: object) -> tuple[str, str | None] | None:
    if type(section) is not dict or section.keys() != {"state", "reason"}:
        return None
    state = section["state"]
    reason = section["reason"]
    if type(state) is not str or state not in ALLOWED_JELLYFIN_STATES:
        return None
    if state == "reachable":
        return ("reachable", None) if reason is None else None
    if reason is not None and (
        type(reason) is not str or reason not in ALLOWED_JELLYFIN_REASONS
    ):
        return None
    return state, reason


def _validate_payload(obj: dict[str, object]) -> MediaDoctorOutcome | None:
    if (
        obj.keys()
        != {"schema_version", "ok", "action", "config", "root", "capacity", "jellyfin"}
        or type(obj["schema_version"]) is not int
        or obj["schema_version"] != _SCHEMA_VERSION
        or obj["ok"] is not True
        or obj["action"] != "doctor"
    ):
        return None
    config = _validate_config_section(obj["config"])
    root = _validate_root_section(obj["root"])
    capacity = _validate_capacity_section(obj["capacity"])
    jellyfin = _validate_jellyfin_section(obj["jellyfin"])
    if config is None or root is None or capacity is None or jellyfin is None:
        return None
    return MediaDoctorOutcome(
        config_ok=config[0],
        config_issues=config[1],
        root_ok=root[0],
        root_reason=root[1],
        capacity_state=capacity[0],
        capacity_reason=capacity[1],
        free_bytes=capacity[2],
        reserve_bytes=capacity[3],
        warning_bytes=capacity[4],
        headroom_bytes=capacity[5],
        jellyfin_state=jellyfin[0],
        jellyfin_reason=jellyfin[1],
    )


def _run_helper(
    environ: Mapping[str, str], *, timeout: float = _HELPER_TIMEOUT_SECONDS
) -> MediaDoctorOutcome | None:
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            _helper_command(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_helper_env(environ),
            start_new_session=True,
        )
    except OSError:
        return None

    outcome: MediaDoctorOutcome | None = None
    succeeded = False
    try:
        stdout_bytes, drain_err = _drain_helper_pipes(process, deadline=deadline)
        if drain_err is None and stdout_bytes is not None:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                returncode = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired, OSError:
                returncode = None
            if returncode == 0:
                parsed = _parse_strict_json_line(stdout_bytes)
                if parsed is not None:
                    outcome = _validate_payload(parsed)
                    succeeded = outcome is not None
    finally:
        _cleanup_process(process, succeeded=succeeded)

    return outcome


def _inspect_executable(program_args: object) -> str:
    if (
        not isinstance(program_args, list)
        or not program_args
        or not isinstance(program_args[0], str)
        or not program_args[0].startswith("/")
    ):
        return "missing"
    try:
        exe = Path(program_args[0])
        return "present" if exe.is_file() and os.access(exe, os.X_OK) else "missing"
    except OSError:
        return "unavailable"


def _inspect_launch_agent_plist(plist_path: Path) -> str:
    try:
        if plist_path.is_symlink():
            return "plist=invalid"
        st = plist_path.stat()
    except FileNotFoundError:
        return "plist=absent"
    except OSError:
        return "plist=unavailable"

    if st.st_size > _MAX_PLIST_BYTES:
        return "plist=invalid"
    try:
        data = plistlib.loads(plist_path.read_bytes())
    except (
        OSError,
        ExpatError,
        ValueError,
        TypeError,
        plistlib.InvalidFileException,
    ):
        return "plist=invalid"
    if not isinstance(data, dict):
        return "plist=invalid"

    label_ok = str(data.get("Label") == JELLYFIN_LAUNCH_AGENT_LABEL).lower()
    run_at_load = str(data.get("RunAtLoad") is True).lower()
    raw_keep_alive = data.get("KeepAlive")
    keep_alive_bool = raw_keep_alive is True or (
        isinstance(raw_keep_alive, dict) and bool(raw_keep_alive)
    )
    keep_alive = str(keep_alive_bool).lower()
    exe_state = _inspect_executable(data.get("ProgramArguments"))
    return (
        f"plist=present label_ok={label_ok} run_at_load={run_at_load} "
        f"keep_alive={keep_alive} executable={exe_state}"
    )


def _inspect_launchctl_state(
    *,
    platform_name: str,
    launchctl_runner: Callable[[], subprocess.CompletedProcess[str]] | None = None,
) -> str:
    if platform_name != "darwin":
        return "unsupported_platform"
    try:
        if launchctl_runner is not None:
            result = launchctl_runner()
        else:
            result = subprocess.run(
                [
                    "/bin/launchctl",
                    "print",
                    f"gui/{os.getuid()}/{JELLYFIN_LAUNCH_AGENT_LABEL}",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_LAUNCHCTL_TIMEOUT_SECONDS,
                check=False,
            )
    except OSError, subprocess.SubprocessError:
        return "unavailable"

    if result.returncode != 0:
        if "Could not find service" in (result.stderr or ""):
            return "not_loaded"
        return "unavailable"
    match = _LAUNCHCTL_STATE_RE.search(result.stdout or "")
    if not match:
        return "loaded"
    return _LAUNCHCTL_STATE_MAP.get(match.group(1).strip(), "loaded")


def inspect_jellyfin_host(
    *,
    home: Path | None = None,
    app_bundle: Path = JELLYFIN_APP_BUNDLE,
    platform_name: str | None = None,
    launchctl_runner: Callable[[], subprocess.CompletedProcess[str]] | None = None,
) -> JellyfinHostMetadata:
    """Read-only noninteractive Jellyfin app/LaunchAgent metadata (no osascript/TCC)."""
    resolved_home = Path.home() if home is None else home
    plat = sys.platform if platform_name is None else platform_name
    try:
        app_state = "present" if app_bundle.is_dir() else "absent"
    except OSError:
        app_state = "unavailable"
    plist_path = (
        resolved_home
        / "Library"
        / "LaunchAgents"
        / f"{JELLYFIN_LAUNCH_AGENT_LABEL}.plist"
    )
    plist_summary = _inspect_launch_agent_plist(plist_path)
    job_state = _inspect_launchctl_state(
        platform_name=plat, launchctl_runner=launchctl_runner
    )
    return JellyfinHostMetadata(
        app_state=app_state,
        plist_summary=plist_summary,
        job_state=job_state,
    )


def _report_capacity(outcome: MediaDoctorOutcome, report: ReportFn) -> None:
    if outcome.capacity_state == "ready":
        report(
            "media capacity",
            True,
            (
                f"ok (free={outcome.free_bytes}B, reserve={outcome.reserve_bytes}B, "
                f"warning_margin={outcome.warning_bytes}B, headroom={outcome.headroom_bytes}B)"
            ),
            "",
        )
        return
    if outcome.capacity_state == "warning":
        print(
            "media capacity: warning "
            f"(below_warning; free={outcome.free_bytes}B, reserve={outcome.reserve_bytes}B, "
            f"warning_margin={outcome.warning_bytes}B, headroom={outcome.headroom_bytes}B)"
        )
        return
    if outcome.capacity_state == "blocked":
        report(
            "media capacity",
            False,
            "",
            (
                f"failed (below_reserve; free={outcome.free_bytes}B, "
                f"reserve={outcome.reserve_bytes}B, warning_margin={outcome.warning_bytes}B)"
            ),
        )
        return
    report("media capacity", False, "", "failed (capacity_unknown)")


def _report_jellyfin(outcome: MediaDoctorOutcome, report: ReportFn) -> None:
    if outcome.jellyfin_state == "reachable":
        report("media jellyfin", True, "reachable", "")
        return
    detail = (
        f"{outcome.jellyfin_state} ({outcome.jellyfin_reason})"
        if outcome.jellyfin_reason
        else outcome.jellyfin_state
    )
    report("media jellyfin", False, "", detail)


def run_doctor_checks(
    environ: Mapping[str, str],
    report: ReportFn,
    *,
    home: Path | None = None,
    timeout: float = _HELPER_TIMEOUT_SECONDS,
) -> None:
    """Emit metadata-only media config, mount, capacity, and Jellyfin doctor checks."""
    outcome = _run_helper(environ, timeout=timeout)
    if outcome is None:
        report("media config", False, "", "helper unavailable")
        report("media root", False, "", "helper unavailable")
        report("media capacity", False, "", "failed (helper unavailable)")
        report("media jellyfin", False, "", "helper unavailable")
    else:
        report(
            "media config",
            outcome.config_ok,
            "ok",
            f"invalid ({', '.join(outcome.config_issues)})",
        )
        report(
            "media root",
            outcome.root_ok,
            "mounted and verified",
            outcome.root_reason or "root_inaccessible",
        )
        _report_capacity(outcome, report)
        _report_jellyfin(outcome, report)

    for line in inspect_jellyfin_host(home=home).lines():
        print(line)
