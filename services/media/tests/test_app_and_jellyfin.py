"""Focused tests for media FastAPI endpoints, privacy guarantees, and Jellyfin adapter."""

from __future__ import annotations

import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fastapi.testclient import TestClient
from nm_core.manifest import discover
from nm_svc_media.app import create_app
from nm_svc_media.config import (
    DEFAULT_RESERVE_BYTES,
    DEFAULT_WARNING_BYTES,
    ENV_JELLYFIN_API_KEY,
    ENV_JELLYFIN_API_ORIGIN,
    ENV_JELLYFIN_WEB_URL,
    ENV_MEDIA_ROOT,
    ENV_MEDIA_VOLUME_UUID,
    load_config,
)
from nm_svc_media.jellyfin import JellyfinClient, JellyfinProbeResult
from nm_svc_media.model import EXTERNAL_COPY_NOTICE
from nm_svc_media.mount import MountCheckResult

REPO_ROOT = Path(__file__).resolve().parents[3]
CANARY_ROOT = "/Volumes/canary-disk-42/media-secret-path"
CANARY_UUID = "12345678-9abc-4def-8123-456789abcdef"
CANARY_ORIGIN = "http://127.0.0.1:18999"
CANARY_WEB_URL = "https://canary-box.example.ts.net:8920"
CANARY_API_KEY = "canary-secret-api-token-9999"


def test_media_manifest_contract():
    manifests = {m.name: m for m in discover(REPO_ROOT)}
    assert "media" in manifests
    media = manifests["media"]
    assert media.route == "/media"
    assert media.port == 8109
    assert media.host == "127.0.0.1"
    assert media.public is False
    assert media.secrets == ("JELLYFIN_API_KEY",)
    assert len(media.schedule) == 1
    assert media.schedule[0].name == "reconcile"
    assert media.schedule[0].cron == "* * * * *"
    assert media.schedule[0].target == "nm_svc_media.reconciler:reconcile_scheduled"


def test_blocked_by_default_health_status_and_no_scaffold_hello(tmp_path: Path):
    db_path = tmp_path / "media.db"
    cfg = load_config({ENV_MEDIA_ROOT: str(tmp_path / "never_created")})
    app = create_app(
        config_loader=lambda: cfg,
        mount_checker=lambda _c: MountCheckResult(
            ok=False, reason="volume_uuid_missing"
        ),
        jellyfin_prober=lambda _c: JellyfinProbeResult(
            state="unconfigured", reason="jellyfin_api_key_missing"
        ),
        database=db_path,
        enable_scheduler=False,
    )

    with TestClient(app) as client:
        # Scaffold hello endpoint must not exist.
        hello = client.get("/media/api/hello")
        assert hello.status_code == 404
        assert hello.headers["cache-control"] == "no-store"

        health = client.get("/media/healthz")
        assert health.status_code == 200
        assert health.headers["cache-control"] == "no-store"
        hbody = health.json()
        assert hbody["status"] == "ok"
        assert hbody["readiness"] == "blocked"
        assert hbody["capacity"] == "unknown"
        assert "root" in hbody["reasons"]
        assert "volume_uuid_missing" in hbody["reasons"]
        assert "jellyfin_api_key_missing" in hbody["reasons"]
        assert "jellyfin_web_url_missing" in hbody["reasons"]

        status = client.get("/media/api/status")
        assert status.status_code == 200
        assert status.headers["cache-control"] == "no-store"
        sbody = status.json()
        assert sbody["readiness"] == "blocked"
        assert sbody["root"] == {
            "readiness": "blocked",
            "reason": "volume_uuid_missing",
            "layout_verified": False,
        }
        assert sbody["capacity"]["state"] == "unknown"
        assert sbody["capacity"]["reserve_bytes"] == DEFAULT_RESERVE_BYTES
        assert sbody["capacity"]["warning_bytes"] == DEFAULT_WARNING_BYTES
        assert sbody["capacity"]["external_copy_notice"] == EXTERNAL_COPY_NOTICE
        assert sbody["jellyfin"] == {
            "state": "unconfigured",
            "reason": "jellyfin_api_key_missing",
            "api_key_configured": False,
            "web_url": None,
            "web_url_state": "missing",
        }
        assert sbody["delivery"] == {"pending_count": 0, "oldest_pending_at": None}

    assert not (tmp_path / "never_created").exists()


def test_readiness_states_ready_warning_blocked_capacity_and_degraded(tmp_path: Path):
    db_path = tmp_path / "media.db"
    base_cfg = load_config(
        {
            ENV_MEDIA_ROOT: CANARY_ROOT,
            ENV_MEDIA_VOLUME_UUID: CANARY_UUID,
            ENV_JELLYFIN_API_ORIGIN: CANARY_ORIGIN,
            ENV_JELLYFIN_WEB_URL: CANARY_WEB_URL,
            ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
        }
    )

    cases = [
        (
            "ready",
            DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES,
            JellyfinProbeResult(state="reachable", reason=None),
            "ready",
            "ready",
            [],
        ),
        (
            "warning",
            DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES - 1,
            JellyfinProbeResult(state="reachable", reason=None),
            "warning",
            "warning",
            ["capacity", "below_warning"],
        ),
        (
            "blocked_capacity",
            DEFAULT_RESERVE_BYTES - 1,
            JellyfinProbeResult(state="reachable", reason=None),
            "blocked",
            "blocked",
            ["capacity", "below_reserve"],
        ),
        (
            "unknown_capacity",
            None,
            JellyfinProbeResult(state="reachable", reason=None),
            "blocked",
            "unknown",
            ["capacity", "capacity_unknown"],
        ),
        (
            "degraded_jellyfin",
            DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES + 100,
            JellyfinProbeResult(state="unreachable", reason="jellyfin_unreachable"),
            "degraded",
            "ready",
            ["jellyfin_unreachable"],
        ),
    ]

    for (
        _label,
        free_bytes,
        jf_result,
        expected_readiness,
        expected_cap,
        expected_reasons,
    ) in cases:
        app = create_app(
            config_loader=lambda: base_cfg,
            mount_checker=lambda _c, fb=free_bytes: MountCheckResult(
                ok=True, reason=None, layout_verified=True, free_bytes=fb
            ),
            jellyfin_prober=lambda _c, jf=jf_result: jf,
            database=db_path,
            enable_scheduler=False,
        )
        with TestClient(app) as client:
            h = client.get("/media/healthz")
            assert h.status_code == 200
            assert h.json()["readiness"] == expected_readiness
            assert h.json()["capacity"] == expected_cap
            assert h.json()["reasons"] == expected_reasons

            s = client.get("/media/api/status")
            assert s.status_code == 200
            assert s.json()["readiness"] == expected_readiness
            assert s.json()["capacity"]["state"] == expected_cap
            assert s.json()["capacity"]["free_bytes"] == free_bytes
            assert s.json()["reasons"] == expected_reasons


def test_privacy_canaries_never_leak_in_healthz_status_or_logs(tmp_path: Path, caplog):
    db_path = tmp_path / "media.db"
    cfg = load_config(
        {
            ENV_MEDIA_ROOT: CANARY_ROOT,
            ENV_MEDIA_VOLUME_UUID: CANARY_UUID,
            ENV_JELLYFIN_API_ORIGIN: CANARY_ORIGIN,
            ENV_JELLYFIN_WEB_URL: CANARY_WEB_URL,
            ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
        }
    )
    app = create_app(
        config_loader=lambda: cfg,
        mount_checker=lambda _c: MountCheckResult(
            ok=True,
            reason=None,
            layout_verified=True,
            free_bytes=DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES,
        ),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
        database=db_path,
        enable_scheduler=False,
    )

    with (
        caplog.at_level(logging.DEBUG, logger="nm_core.media"),
        TestClient(app) as client,
    ):
        health_text = client.get("/media/healthz").text
        status_resp = client.get("/media/api/status")
        status_text = status_resp.text

    # /media/healthz must never contain ANY canary, including NM_JELLYFIN_WEB_URL.
    for canary in (
        CANARY_ROOT,
        CANARY_UUID,
        CANARY_ORIGIN,
        CANARY_WEB_URL,
        CANARY_API_KEY,
    ):
        assert canary not in health_text
        assert canary.lower() not in health_text.lower()

    # /media/api/status returns validated NM_JELLYFIN_WEB_URL ONLY as jellyfin.web_url,
    # and never leaks root path, UUID, API origin, or API key.
    assert status_resp.json()["jellyfin"]["web_url"] == CANARY_WEB_URL
    for secret_canary in (CANARY_ROOT, CANARY_UUID, CANARY_ORIGIN, CANARY_API_KEY):
        assert secret_canary not in status_text
        assert secret_canary.lower() not in status_text.lower()

    # Logs must never contain ANY canary, including NM_JELLYFIN_WEB_URL.
    log_text = caplog.text
    for canary in (
        CANARY_ROOT,
        CANARY_UUID,
        CANARY_ORIGIN,
        CANARY_WEB_URL,
        CANARY_API_KEY,
    ):
        assert canary not in log_text
        assert canary.lower() not in log_text.lower()


def test_invalid_web_url_is_never_echoed_in_status(tmp_path: Path):
    db_path = tmp_path / "media.db"
    bad_url = "https://user:supersecret@public.example.com:8096/private"
    cfg = load_config(
        {
            ENV_MEDIA_ROOT: CANARY_ROOT,
            ENV_MEDIA_VOLUME_UUID: CANARY_UUID,
            ENV_JELLYFIN_WEB_URL: bad_url,
            ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
        }
    )
    app = create_app(
        config_loader=lambda: cfg,
        mount_checker=lambda _c: MountCheckResult(
            ok=True,
            reason=None,
            layout_verified=True,
            free_bytes=DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES,
        ),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
        database=db_path,
        enable_scheduler=False,
    )
    with TestClient(app) as client:
        resp = client.get("/media/api/status")
        assert resp.status_code == 200
        assert resp.json()["readiness"] == "degraded"
        assert resp.json()["jellyfin"]["web_url"] is None
        assert resp.json()["jellyfin"]["web_url_state"] == "invalid"
        assert "supersecret" not in resp.text
        assert "public.example.com" not in resp.text


def test_request_guard_rejects_cross_origin_mutation(tmp_path: Path):
    db_path = tmp_path / "media.db"
    app = create_app(
        config_loader=lambda: load_config({}),
        mount_checker=lambda _c: MountCheckResult(
            ok=False, reason="volume_uuid_missing"
        ),
        jellyfin_prober=lambda _c: JellyfinProbeResult(
            state="unconfigured", reason="jellyfin_api_key_missing"
        ),
        database=db_path,
        enable_scheduler=False,
    )
    with TestClient(app) as client:
        resp = client.post(
            "/media/api/status",
            headers={"Origin": "https://evil.example.invalid"},
        )
        assert resp.status_code == 403
        assert resp.headers["cache-control"] == "no-store"


def test_jellyfin_loopback_adapter_auth_redirects_proxies_and_timeout(monkeypatch):
    received_headers: list[str | None] = []
    mode = {"status": 200, "delay": 0.0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received_headers.append(self.headers.get("Authorization"))
            if mode["delay"]:
                time.sleep(mode["delay"])
            self.send_response(mode["status"])
            if 300 <= mode["status"] < 400:
                self.send_header("Location", "http://127.0.0.1:9/redirected")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ServerName":"private-canary-name"}')

        def log_message(self, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    # Verify environment proxy variables are completely ignored.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    try:
        cfg = load_config(
            {
                ENV_JELLYFIN_API_ORIGIN: f"http://127.0.0.1:{port}",
                ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
            }
        )
        client = JellyfinClient(timeout=0.3)

        # 200 OK with auth header.
        res_ok = client.probe(cfg)
        assert res_ok == JellyfinProbeResult(state="reachable", reason=None)
        assert received_headers[-1] == f'MediaBrowser Token="{CANARY_API_KEY}"'

        # 401 -> auth_failed.
        mode["status"] = 401
        assert client.probe(cfg) == JellyfinProbeResult(
            state="auth_failed", reason="jellyfin_auth_failed"
        )

        # 302 -> redirect rejected without following.
        mode["status"] = 302
        assert client.probe(cfg) == JellyfinProbeResult(
            state="unreachable", reason="jellyfin_redirect_rejected"
        )

        # 500 -> bounded http error, no body leaked.
        mode["status"] = 500
        res_500 = client.probe(cfg)
        assert res_500 == JellyfinProbeResult(
            state="unreachable", reason="jellyfin_http_error"
        )
        assert "private-canary-name" not in repr(res_500)

        # Timeout -> jellyfin_timeout.
        mode["status"] = 200
        mode["delay"] = 0.6
        assert client.probe(cfg) == JellyfinProbeResult(
            state="unreachable", reason="jellyfin_timeout"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
