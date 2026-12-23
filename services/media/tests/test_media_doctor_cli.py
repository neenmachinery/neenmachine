"""Focused tests for `nm_svc_media.doctor_cli` shared config/mount/capacity/Jellyfin rules."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_svc_media.app import create_app
from nm_svc_media.config import (
    DEFAULT_RESERVE_BYTES,
    DEFAULT_WARNING_BYTES,
    ENV_JELLYFIN_API_KEY,
    ENV_JELLYFIN_API_ORIGIN,
    ENV_JELLYFIN_WEB_URL,
    ENV_MEDIA_RESERVE_BYTES,
    ENV_MEDIA_ROOT,
    ENV_MEDIA_STABLE_SECONDS,
    ENV_MEDIA_VOLUME_UUID,
    ENV_MEDIA_WARNING_BYTES,
    MAX_INT64,
    load_config,
)
from nm_svc_media.doctor_cli import collect_doctor_payload, run_cli
from nm_svc_media.jellyfin import JellyfinProbeResult
from nm_svc_media.mount import (
    LAYOUT_DIRS,
    BootVolumeFacts,
    MountCheckResult,
    MountGuard,
)

CANARY_UUID = "11111111-2222-4333-8444-555555555555"
OTHER_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CANARY_API_KEY = "canary-jellyfin-api-token-7788"
CANARY_WEB_URL = "https://canary-media-host.example.ts.net:8920"
CANARY_VOLUME_NAME = "CANARY-VOL-NAME-7788"
CANARY_DEVICE = "/dev/disk99s1"
CANARY_MOVIE_FILE = "Canary Secret Title (2024).mkv"


def _make_mounted_layout(tmp_path: Path) -> tuple[Path, Path, int]:
    mount_point = (tmp_path / "canary-mount-point").resolve()
    media_root = mount_point / "canary-media-root"
    for child in LAYOUT_DIRS:
        (media_root / child).mkdir(parents=True)
    (media_root / "incoming" / CANARY_MOVIE_FILE).write_bytes(b"fixture")
    (media_root / "Movies" / CANARY_MOVIE_FILE).write_bytes(b"fixture")
    return mount_point, media_root, os.lstat(mount_point).st_dev


def _make_guard(
    cfg,
    *,
    mount_point: Path,
    mount_dev: int,
    free_bytes: int | None,
    disk_info: dict | None = None,
    boot_devs: frozenset[int] | None = None,
) -> MountGuard:
    info = (
        {
            "MountPoint": str(mount_point),
            "VolumeUUID": CANARY_UUID,
            "VolumeName": CANARY_VOLUME_NAME,
            "DeviceNode": CANARY_DEVICE,
            "Mounted": True,
            "WritableVolume": True,
        }
        if disk_info is None
        else disk_info
    )
    return MountGuard(
        cfg,
        disk_info_reader=lambda _target: info,
        boot_facts_reader=lambda: BootVolumeFacts(
            boot_devs=frozenset({mount_dev + 999}) if boot_devs is None else boot_devs
        ),
        free_bytes_reader=lambda _fd: free_bytes,
        platform_name="darwin",
    )


def _valid_env(media_root: Path, **overrides: str) -> dict[str, str]:
    env = {
        ENV_MEDIA_ROOT: str(media_root),
        ENV_MEDIA_VOLUME_UUID: CANARY_UUID,
        ENV_JELLYFIN_API_ORIGIN: "http://127.0.0.1:8096",
        ENV_JELLYFIN_WEB_URL: CANARY_WEB_URL,
        ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
    }
    env.update(overrides)
    return env


@pytest.mark.parametrize(
    (
        "extra_env",
        "free_bytes",
        "expected_state",
        "expected_reason",
        "expected_headroom",
    ),
    [
        # Default 200 GiB reserve + 100 GiB warning margin
        (
            {},
            DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES,
            "ready",
            None,
            DEFAULT_WARNING_BYTES,
        ),
        (
            {},
            DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES - 1,
            "warning",
            "below_warning",
            DEFAULT_WARNING_BYTES - 1,
        ),
        (
            {},
            DEFAULT_RESERVE_BYTES,
            "warning",
            "below_warning",
            0,
        ),
        (
            {},
            DEFAULT_RESERVE_BYTES - 1,
            "blocked",
            "below_reserve",
            0,
        ),
        (
            {},
            None,
            "unknown",
            "capacity_unknown",
            None,
        ),
        # Configurable reserve (50 GiB) and warning margin (25 GiB)
        (
            {
                ENV_MEDIA_RESERVE_BYTES: str(50 * 1024**3),
                ENV_MEDIA_WARNING_BYTES: str(25 * 1024**3),
            },
            75 * 1024**3,
            "ready",
            None,
            25 * 1024**3,
        ),
        (
            {
                ENV_MEDIA_RESERVE_BYTES: str(50 * 1024**3),
                ENV_MEDIA_WARNING_BYTES: str(25 * 1024**3),
            },
            75 * 1024**3 - 1,
            "warning",
            "below_warning",
            25 * 1024**3 - 1,
        ),
        (
            {
                ENV_MEDIA_RESERVE_BYTES: str(50 * 1024**3),
                ENV_MEDIA_WARNING_BYTES: str(25 * 1024**3),
            },
            50 * 1024**3,
            "warning",
            "below_warning",
            0,
        ),
        (
            {
                ENV_MEDIA_RESERVE_BYTES: str(50 * 1024**3),
                ENV_MEDIA_WARNING_BYTES: str(25 * 1024**3),
            },
            50 * 1024**3 - 1,
            "blocked",
            "below_reserve",
            0,
        ),
        # Zero warning margin: exact reserve passes, one below fails
        (
            {
                ENV_MEDIA_RESERVE_BYTES: str(10 * 1024**3),
                ENV_MEDIA_WARNING_BYTES: "0",
            },
            10 * 1024**3,
            "ready",
            None,
            0,
        ),
        (
            {
                ENV_MEDIA_RESERVE_BYTES: str(10 * 1024**3),
                ENV_MEDIA_WARNING_BYTES: "0",
            },
            10 * 1024**3 - 1,
            "blocked",
            "below_reserve",
            0,
        ),
        # Overflow-safe MAX_INT64 reserve + warning
        (
            {
                ENV_MEDIA_RESERVE_BYTES: str(MAX_INT64),
                ENV_MEDIA_WARNING_BYTES: str(MAX_INT64),
            },
            MAX_INT64,
            "warning",
            "below_warning",
            0,
        ),
        (
            {
                ENV_MEDIA_RESERVE_BYTES: str(MAX_INT64),
                ENV_MEDIA_WARNING_BYTES: str(MAX_INT64),
            },
            MAX_INT64 - 1,
            "blocked",
            "below_reserve",
            0,
        ),
    ],
)
def test_doctor_cli_exact_capacity_thresholds_and_privacy(
    tmp_path: Path,
    extra_env: dict[str, str],
    free_bytes: int | None,
    expected_state: str,
    expected_reason: str | None,
    expected_headroom: int | None,
):
    mount_point, media_root, mount_dev = _make_mounted_layout(tmp_path)
    cfg = load_config(_valid_env(media_root, **extra_env))
    out = io.StringIO()
    rc = run_cli(
        [],
        config_loader=lambda: cfg,
        mount_checker=lambda c: _make_guard(
            c, mount_point=mount_point, mount_dev=mount_dev, free_bytes=free_bytes
        ).check(),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
        stdout=out,
    )
    assert rc == 0
    raw = out.getvalue()
    payload = json.loads(raw)
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["action"] == "doctor"
    assert payload["config"] == {"ok": True, "issues": []}
    assert payload["root"] == {"ok": True, "layout_verified": True, "reason": None}
    assert payload["capacity"]["state"] == expected_state
    assert payload["capacity"]["reason"] == expected_reason
    assert payload["capacity"]["headroom_bytes"] == expected_headroom
    assert payload["jellyfin"] == {"state": "reachable", "reason": None}

    for canary in (
        str(mount_point),
        str(media_root),
        "canary-mount-point",
        "canary-media-root",
        CANARY_UUID,
        CANARY_API_KEY,
        CANARY_WEB_URL,
        "canary-media-host.example.ts.net",
        CANARY_VOLUME_NAME,
        CANARY_DEVICE,
        CANARY_MOVIE_FILE,
        "127.0.0.1:8096",
    ):
        assert canary not in raw


@pytest.mark.parametrize(
    ("scenario", "expected_reason"),
    [
        ("unmounted", "volume_unmounted"),
        ("wrong_uuid", "volume_uuid_mismatch"),
        ("boot_volume", "boot_volume"),
        ("root_missing", "root_missing"),
        ("root_symlink", "root_symlink"),
        ("layout_missing", "layout_missing"),
        ("read_only", "volume_read_only"),
        ("locked", "volume_locked"),
    ],
)
def test_doctor_cli_mount_failures_force_unknown_capacity_and_never_create_paths(
    tmp_path: Path, scenario: str, expected_reason: str
):
    mount_point, media_root, mount_dev = _make_mounted_layout(tmp_path)
    target_root = media_root
    disk_info: dict[str, object] = {
        "MountPoint": str(mount_point),
        "VolumeUUID": CANARY_UUID,
        "Mounted": True,
        "WritableVolume": True,
    }
    boot_devs = frozenset({mount_dev + 999})

    if scenario == "unmounted":
        disk_info["Mounted"] = False
    elif scenario == "wrong_uuid":
        disk_info["VolumeUUID"] = OTHER_UUID
    elif scenario == "boot_volume":
        boot_devs = frozenset({mount_dev})
    elif scenario == "root_missing":
        target_root = mount_point / "never-created-root"
    elif scenario == "root_symlink":
        link_root = mount_point / "symlink-root"
        link_root.symlink_to(media_root)
        target_root = link_root
    elif scenario == "layout_missing":
        (media_root / "Movies" / CANARY_MOVIE_FILE).unlink()
        (media_root / "Movies").rmdir()
    elif scenario == "read_only":
        disk_info["WritableVolume"] = False
    elif scenario == "locked":
        disk_info["Locked"] = True

    cfg = load_config(_valid_env(target_root))
    payload = collect_doctor_payload(
        config_loader=lambda: cfg,
        mount_checker=lambda c: _make_guard(
            c,
            mount_point=mount_point,
            mount_dev=mount_dev,
            free_bytes=DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES + 10**9,
            disk_info=disk_info,
            boot_devs=boot_devs,
        ).check(),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
    )
    assert payload["root"] == {
        "ok": False,
        "layout_verified": False,
        "reason": expected_reason,
    }
    assert payload["capacity"]["state"] == "unknown"
    assert payload["capacity"]["reason"] == "capacity_unknown"
    if scenario == "root_missing":
        assert not target_root.exists()


def test_doctor_cli_matches_service_healthz_capacity_semantics(tmp_path: Path):
    _mount_point, media_root, _mount_dev = _make_mounted_layout(tmp_path)
    cfg = load_config(_valid_env(media_root))

    cases = [
        (DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES, "ready", "ready"),
        (DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES - 1, "warning", "warning"),
        (DEFAULT_RESERVE_BYTES, "warning", "warning"),
        (DEFAULT_RESERVE_BYTES - 1, "blocked", "blocked"),
        (None, "unknown", "blocked"),
    ]
    for idx, (free_bytes, expected_capacity, expected_readiness) in enumerate(cases):
        mount_res = MountCheckResult(
            ok=True, reason=None, layout_verified=True, free_bytes=free_bytes
        )
        jf_res = JellyfinProbeResult(state="reachable", reason=None)

        doc_payload = collect_doctor_payload(
            config_loader=lambda: cfg,
            mount_checker=lambda _c, r=mount_res: r,
            jellyfin_prober=lambda _c, r=jf_res: r,
        )
        app = create_app(
            config_loader=lambda: cfg,
            mount_checker=lambda _c, r=mount_res: r,
            jellyfin_prober=lambda _c, r=jf_res: r,
            database=tmp_path / f"media-{idx}.db",
            enable_scheduler=False,
        )
        with TestClient(app) as client:
            health = client.get("/media/healthz").json()
        assert (
            doc_payload["capacity"]["state"] == health["capacity"] == expected_capacity
        )
        assert health["readiness"] == expected_readiness


def test_doctor_cli_invalid_config_and_bad_argv(tmp_path: Path):
    cfg = load_config(
        {
            ENV_MEDIA_ROOT: "relative/bad/path",
            ENV_MEDIA_VOLUME_UUID: "bad-uuid-canary",
            ENV_MEDIA_RESERVE_BYTES: "0",
            ENV_MEDIA_WARNING_BYTES: "-5",
            ENV_MEDIA_STABLE_SECONDS: "5",
            ENV_JELLYFIN_API_ORIGIN: "https://public.example.com:8096",
            ENV_JELLYFIN_WEB_URL: "https://public.example.com/web",
        }
    )
    out = io.StringIO()
    assert (
        run_cli(
            [],
            config_loader=lambda: cfg,
            mount_checker=lambda c: MountGuard(c, platform_name="darwin").check(),
            jellyfin_prober=lambda _c: JellyfinProbeResult(
                state="misconfigured", reason="jellyfin_api_origin_invalid"
            ),
            stdout=out,
        )
        == 0
    )
    raw = out.getvalue()
    payload = json.loads(raw)
    assert payload["config"]["ok"] is False
    assert set(payload["config"]["issues"]) == {
        "root_path_invalid",
        "volume_uuid_invalid",
        "reserve_bytes_invalid",
        "warning_bytes_invalid",
        "stable_seconds_invalid",
        "jellyfin_api_origin_invalid",
        "jellyfin_web_url_invalid",
        "jellyfin_api_key_missing",
    }
    assert payload["root"]["ok"] is False
    assert payload["capacity"]["state"] == "unknown"
    assert "bad-uuid-canary" not in raw
    assert "public.example.com" not in raw
    assert "relative/bad/path" not in raw

    # Extra CLI arguments are rejected.
    assert run_cli(["--extra"], stdout=io.StringIO()) == 1
