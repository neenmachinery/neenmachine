"""Read-only subprocess doctor helper owned by `services/media`.

Invoked by `nm_platform.media_doctor` as `python -I -m nm_svc_media.doctor_cli`
so `nm_platform` never imports any `nm_svc_*` package while `services/media`
remains the single owner of config parsing, `MountGuard`, overflow-safe
capacity thresholds, and loopback Jellyfin probing.

Wire protocol v1 (single-line strict JSON on stdout; exit 0 on completed
read-only evaluation):
- `{"schema_version":1,"ok":true,"action":"doctor","config":{...},"root":{...},"capacity":{...},"jellyfin":{...}}`

Never creates paths or files, never prints absolute paths, volume UUIDs,
volume names, device paths, Jellyfin origins/URLs, API keys, or filenames.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import TextIO

from .config import (
    CapacityAssessment,
    MediaConfig,
    evaluate_capacity,
    load_config,
)
from .jellyfin import JellyfinProbeResult, probe_jellyfin
from .mount import MountCheckResult, MountGuard

SCHEMA_VERSION = 1

ConfigLoader = Callable[[], MediaConfig]
MountChecker = Callable[[MediaConfig], MountCheckResult]
JellyfinProber = Callable[[MediaConfig], JellyfinProbeResult]


def _default_mount_check(cfg: MediaConfig) -> MountCheckResult:
    return MountGuard(cfg).check()


def _emit(out: TextIO, payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n"
    written = out.write(encoded)
    if type(written) is not int or written != len(encoded):
        raise OSError("short write on protocol stdout")
    out.flush()


def collect_doctor_payload(
    *,
    config_loader: ConfigLoader = load_config,
    mount_checker: MountChecker = _default_mount_check,
    jellyfin_prober: JellyfinProber = probe_jellyfin,
) -> dict[str, object]:
    """Run read-only media config, mount, capacity, and Jellyfin checks."""
    cfg = config_loader()
    mount = mount_checker(cfg)
    mount_ok = bool(mount.ok and mount.layout_verified)
    capacity: CapacityAssessment = evaluate_capacity(
        mount.free_bytes if mount_ok else None,
        cfg.reserve_bytes,
        cfg.warning_bytes,
    )
    jellyfin = jellyfin_prober(cfg)
    root_reason = None if mount_ok else (mount.reason or "root_inaccessible")
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "action": "doctor",
        "config": {
            "ok": not cfg.all_issues,
            "issues": list(cfg.all_issues),
        },
        "root": {
            "ok": mount_ok,
            "layout_verified": bool(mount.layout_verified),
            "reason": root_reason,
        },
        "capacity": {
            "state": capacity.state,
            "reason": capacity.reason,
            "free_bytes": capacity.free_bytes,
            "reserve_bytes": capacity.reserve_bytes,
            "warning_bytes": capacity.warning_bytes,
            "headroom_bytes": capacity.headroom_bytes,
        },
        "jellyfin": {
            "state": jellyfin.state,
            "reason": jellyfin.reason,
        },
    }


def run_cli(
    argv: list[str],
    *,
    config_loader: ConfigLoader = load_config,
    mount_checker: MountChecker = _default_mount_check,
    jellyfin_prober: JellyfinProber = probe_jellyfin,
    stdout: TextIO | None = None,
) -> int:
    """Execute read-only media doctor diagnostics and emit fixed JSON."""
    if argv:
        return 1
    out = sys.stdout if stdout is None else stdout
    try:
        payload = collect_doctor_payload(
            config_loader=config_loader,
            mount_checker=mount_checker,
            jellyfin_prober=jellyfin_prober,
        )
        _emit(out, payload)
    except OSError, ValueError:
        return 1
    return 0


def main() -> int:
    return run_cli(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
