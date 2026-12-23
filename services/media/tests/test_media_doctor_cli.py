"""Focused tests for `nm_svc_media.doctor_cli` wire serialization and privacy."""

from __future__ import annotations

import io
import json
from pathlib import Path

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
    load_config,
)
from nm_svc_media.doctor_cli import collect_doctor_payload, run_cli
from nm_svc_media.jellyfin import JellyfinProbeResult
from nm_svc_media.mount import MountCheckResult

CANARY_UUID = "11111111-2222-4333-8444-555555555555"
CANARY_API_KEY = "canary-jellyfin-api-token-7788"
CANARY_WEB_URL = "https://canary-media-host.example.ts.net:8920"


def test_doctor_cli_serialization_and_privacy(tmp_path: Path):
    media_root = (tmp_path / "canary-mount-point" / "canary-media-root").resolve()
    cfg = load_config(
        {
            ENV_MEDIA_ROOT: str(media_root),
            ENV_MEDIA_VOLUME_UUID: CANARY_UUID,
            ENV_JELLYFIN_API_ORIGIN: "http://127.0.0.1:8096",
            ENV_JELLYFIN_WEB_URL: CANARY_WEB_URL,
            ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
        }
    )
    free_bytes = DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES
    out = io.StringIO()
    rc = run_cli(
        [],
        config_loader=lambda: cfg,
        mount_checker=lambda _c: MountCheckResult(
            ok=True, reason=None, layout_verified=True, free_bytes=free_bytes
        ),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
        stdout=out,
    )
    assert rc == 0
    raw = out.getvalue()
    assert raw.endswith("\n") and len(raw.splitlines()) == 1
    payload = json.loads(raw)
    assert payload == {
        "schema_version": 1,
        "ok": True,
        "action": "doctor",
        "config": {"ok": True, "issues": []},
        "root": {"ok": True, "layout_verified": True, "reason": None},
        "capacity": {
            "state": "ready",
            "reason": None,
            "free_bytes": free_bytes,
            "reserve_bytes": DEFAULT_RESERVE_BYTES,
            "warning_bytes": DEFAULT_WARNING_BYTES,
            "headroom_bytes": DEFAULT_WARNING_BYTES,
        },
        "jellyfin": {"state": "reachable", "reason": None},
    }

    for canary in (
        str(media_root),
        "canary-mount-point",
        "canary-media-root",
        CANARY_UUID,
        CANARY_API_KEY,
        CANARY_WEB_URL,
        "canary-media-host.example.ts.net",
        "127.0.0.1:8096",
    ):
        assert canary not in raw

    # A failed mount check forces capacity to unknown even if free_bytes is populated.
    unmounted_payload = collect_doctor_payload(
        config_loader=lambda: cfg,
        mount_checker=lambda _c: MountCheckResult(
            ok=False,
            reason="volume_unmounted",
            layout_verified=False,
            free_bytes=free_bytes + 10**9,
        ),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
    )
    assert unmounted_payload["root"] == {
        "ok": False,
        "layout_verified": False,
        "reason": "volume_unmounted",
    }
    assert unmounted_payload["capacity"]["state"] == "unknown"
    assert unmounted_payload["capacity"]["reason"] == "capacity_unknown"


def test_doctor_cli_invalid_config_and_bad_argv():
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
            mount_checker=lambda _c: MountCheckResult(
                ok=False,
                reason="root_path_invalid",
                layout_verified=False,
                free_bytes=None,
            ),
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
