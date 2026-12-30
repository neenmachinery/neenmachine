"""Risk-justified tests for NM-292 slice C3 durable Jellyfin refresh and timeline outboxes.

Covers:
- Atomic post-commit outbox creation and delivery strictly after import commit
- Destination tree verification (full member set, kind, inode/size/mtime, SHA-256, mount)
  before every Jellyfin refresh attempt
- Fixed PII-free timeline post to profile `neenmachine` using slice-A idempotency key,
  including real-timeline accepted-then-disconnected retry without duplicate posts/events
- Bounded exponential retry with deterministic clocks/randomness and separate per-kind bookkeeping
- Outage/restart durability, repeated-retry health/status reporting, and zero import reversal
- Privacy canary isolation across SQLite, timeline payloads, API responses, and logs
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import nm_svc_media
import pytest
from fastapi.testclient import TestClient
from nm_svc_media import storage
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
    MediaConfig,
    load_config,
)
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinMovieMatch,
    JellyfinProbeResult,
    JellyfinRefreshResult,
    JellyfinSearchResult,
)
from nm_svc_media.model import ConflictError, ValidationError
from nm_svc_media.mount import BootVolumeFacts, MountCheckResult, MountGuard
from nm_svc_media.outbox import (
    INITIAL_RETRY_DELAY_SECONDS,
    MAX_RETRY_DELAY_SECONDS,
    compute_retry_delay_seconds,
    deliver_pending_outboxes,
)
from nm_svc_media.reconciler import reconcile_once
from nm_svc_media.timeline_client import (
    TIMELINE_AUTHOR,
    TIMELINE_IMPORT_BODY,
    TIMELINE_PROFILE,
    TimelineClient,
    TimelinePostResult,
)
from nm_svc_timeline import app as timeline_app
from nm_svc_timeline import storage as timeline_storage

TEST_UUID = "11111111-2222-4333-8444-555555555555"
BOOT_GROUP_ID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
TEST_API_KEY = "canary-c3-secret-token-98765"
TEST_WEB_URL = "https://canary-jellyfin.example.ts.net:8920"
RESERVE_BYTES = 200_000_000_000
WARNING_BYTES = 100_000_000_000


class _SimulatedCrash(RuntimeError):
    """Deterministic crash injected at a delivery or transition boundary."""


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = (
            datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC) if start is None else start
        )

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


class _DynamicMountController:
    def __init__(
        self,
        media_root: Path,
        mount_point: Path,
        *,
        free_bytes: int | None = 500_000_000_000,
    ) -> None:
        self.media_root = media_root
        self.mount_point = mount_point
        self.free_bytes: int | None = free_bytes
        self.mounted = True
        self.wrong_uuid = False
        self.mount_dev = os.lstat(mount_point).st_dev
        self._boot_facts = BootVolumeFacts(
            boot_devs=frozenset({self.mount_dev + 999}),
            volume_group_id=BOOT_GROUP_ID,
        )

    def _disk_info(self, _target: str) -> dict[str, Any] | None:
        if not self.mounted:
            return None
        return {
            "MountPoint": str(self.mount_point),
            "VolumeUUID": (
                "99999999-8888-4777-8666-555555555555" if self.wrong_uuid else TEST_UUID
            ),
            "Bootable": False,
            "SystemImage": False,
            "OSInternalMedia": False,
            "Locked": False,
            "WritableVolume": True,
            "APFSVolumeGroupID": "12345678-1234-4123-8123-1234567890AB",
        }

    def factory(self, cfg: MediaConfig) -> MountGuard:
        return MountGuard(
            cfg,
            disk_info_reader=self._disk_info,
            boot_facts_reader=lambda: self._boot_facts,
            free_bytes_reader=lambda _fd: self.free_bytes,
            platform_name="darwin",
        )


class _StubJellyfin(JellyfinClient):
    def __init__(
        self,
        *,
        search_responses: dict[tuple[str, int], JellyfinSearchResult] | None = None,
        refresh_result: JellyfinRefreshResult | None = None,
        refresh_exception: Exception | None = None,
    ) -> None:
        super().__init__()
        self._search_responses = {} if search_responses is None else search_responses
        self.refresh_result = (
            JellyfinRefreshResult(ok=True, reason=None)
            if refresh_result is None
            else refresh_result
        )
        self.refresh_exception = refresh_exception
        self.refresh_calls = 0

    def search_movies(
        self, config: MediaConfig, *, title: str, year: int
    ) -> JellyfinSearchResult:
        del config
        return self._search_responses.get(
            (title, year), JellyfinSearchResult(ok=True, items=())
        )

    def refresh_library(self, config: MediaConfig) -> JellyfinRefreshResult:
        del config
        self.refresh_calls += 1
        if self.refresh_exception is not None:
            raise self.refresh_exception
        return self.refresh_result


class _StubTimeline(TimelineClient):
    def __init__(
        self,
        *,
        result: TimelinePostResult | None = None,
        exception: Exception | None = None,
    ) -> None:
        super().__init__(port=8108)
        self.result = (
            TimelinePostResult(ok=True, replayed=False, reason=None)
            if result is None
            else result
        )
        self.exception = exception
        self.keys: list[str] = []

    def post_movie_imported(self, *, idempotency_key: str) -> TimelinePostResult:
        self.keys.append(idempotency_key)
        if self.exception is not None:
            raise self.exception
        return self.result


def _install_no_fs_mutation_guards(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail immediately if delivery ever attempts unlink, link, copy, move, or rename."""
    violations: list[str] = []

    def _forbid(name: str):
        def _blocked(*args, **kwargs):
            violations.append(f"{name}({args!r}, {kwargs!r})")
            raise AssertionError(f"Forbidden filesystem mutation during C3: {name}")

        return _blocked

    for attr in ("unlink", "remove", "link", "rename", "replace", "rmdir"):
        monkeypatch.setattr(os, attr, _forbid(f"os.{attr}"))
    for attr in ("copy", "copy2", "copyfile", "move", "rmtree"):
        monkeypatch.setattr(shutil, attr, _forbid(f"shutil.{attr}"))
    return violations


def _setup_env(
    tmp_path: Path,
    *,
    jellyfin_origin: str = "http://127.0.0.1:8096",
    api_key: str = TEST_API_KEY,
    free_bytes: int | None = 500_000_000_000,
) -> tuple[Path, Path, MediaConfig, _DynamicMountController]:
    mount_point = (tmp_path / "ext_vol").resolve()
    mount_point.mkdir()
    media_root = mount_point / "media"
    db_path = tmp_path / "data" / "media.db"
    storage.initialize(db_path)

    cfg = load_config(
        {
            ENV_MEDIA_ROOT: str(media_root),
            ENV_MEDIA_VOLUME_UUID: TEST_UUID,
            ENV_MEDIA_RESERVE_BYTES: str(RESERVE_BYTES),
            ENV_MEDIA_WARNING_BYTES: str(WARNING_BYTES),
            ENV_MEDIA_STABLE_SECONDS: "30",
            ENV_JELLYFIN_API_ORIGIN: jellyfin_origin,
            ENV_JELLYFIN_WEB_URL: TEST_WEB_URL,
            ENV_JELLYFIN_API_KEY: api_key,
        }
    )
    ctl = _DynamicMountController(media_root, mount_point, free_bytes=free_bytes)
    assert ctl.factory(cfg).init_layout().ok
    return media_root, db_path, cfg, ctl


def _write_incoming_files(media_root: Path, files: dict[str, bytes]) -> None:
    incoming = media_root / "incoming"
    for name, payload in files.items():
        (incoming / name).write_bytes(payload)


def _import_movie_leaving_outboxes_pending(
    media_root: Path,
    db_path: Path,
    cfg: MediaConfig,
    ctl: _DynamicMountController,
    *,
    files: dict[str, bytes] | None = None,
    title: str = "Amber Horizon",
    year: int = 2001,
    provider_id: str = "tmdb-canary-4242",
) -> tuple[str, str, _FakeClock]:
    """Run C1+C2 to commit one movie import without running C3 yet."""
    movie_files = (
        {
            "Amber.Horizon.2001.1080p.BluRay.mkv": b"amber-video-bytes-0123456789",
            "Amber.Horizon.2001.1080p.BluRay.en.srt": b"1\n00:00:01,000 --> 00:00:02,000\nHi\n",
            "Amber.Horizon.2001.1080p.BluRay.fr.vtt": b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nSalut\n",
        }
        if files is None
        else files
    )
    _write_incoming_files(media_root, movie_files)
    clock = _FakeClock()
    jf = _StubJellyfin(
        search_responses={
            (title, year): JellyfinSearchResult(
                ok=True,
                items=(
                    JellyfinMovieMatch(
                        title=title,
                        year=year,
                        provider_kind="tmdb",
                        provider_id=provider_id,
                    ),
                ),
            )
        }
    )
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        deliver_outboxes=False,
    )
    clock.advance(30)
    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        deliver_outboxes=False,
    )
    assert summary.imported == 1

    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute("SELECT id, candidate_id FROM imports").fetchone()
    assert row is not None
    return str(row[1]), str(row[0]), clock


class _RealTimelineServer:
    """Real loopback HTTPServer forwarding to the real FastAPI `timeline` app + SQLite DB."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.data_dir = tmp_path / "timeline_data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("NM_DATA_DIR", str(self.data_dir))
        timeline_storage.initialize()
        self.client = TestClient(timeline_app.app)
        resp = self.client.put(
            f"/timeline/api/profiles/{TIMELINE_PROFILE}",
            json={"display_name": "neenmachine"},
            headers={"X-Neenmachine-Author": "operator"},
        )
        assert resp.status_code in (200, 201)

        self.requests: list[tuple[str, dict[str, Any], str | None]] = []
        self.drop_after_accept_once = False
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                author = self.headers.get("X-Neenmachine-Author")
                parent.requests.append((self.path, payload, author))

                headers = {"Content-Type": "application/json"}
                if author is not None:
                    headers["X-Neenmachine-Author"] = author
                asgi_resp = parent.client.post(self.path, json=payload, headers=headers)

                if parent.drop_after_accept_once and asgi_resp.status_code in (
                    200,
                    201,
                ):
                    parent.drop_after_accept_once = False
                    # Post is durably committed in real timeline SQLite; drop connection pre-response.
                    self.connection.close()
                    return

                self.send_response(asgi_resp.status_code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(asgi_resp.content)

            def log_message(self, *_args):
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)
        self.client.close()


class _LocalJellyfinServer:
    """Real loopback HTTPServer serving Jellyfin movie search and library refresh."""

    def __init__(self, *, title: str, year: int) -> None:
        self.refresh_headers: list[str | None] = []
        self.refresh_paths: list[str] = []
        self.refresh_status = 204
        self.refresh_delay = 0.0
        self.search_calls = 0
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/Items/RemoteSearch/Movie":
                    parent.search_calls += 1
                    body = json.dumps(
                        [
                            {
                                "Name": title,
                                "ProductionYear": year,
                                "ProviderIds": {"Tmdb": "tmdb-canary-4242"},
                            }
                        ]
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == "/Library/Refresh":
                    parent.refresh_paths.append(self.path)
                    parent.refresh_headers.append(self.headers.get("Authorization"))
                    if parent.refresh_delay:
                        time.sleep(parent.refresh_delay)
                    self.send_response(parent.refresh_status)
                    if 300 <= parent.refresh_status < 400:
                        self.send_header("Location", "http://127.0.0.1:9/redirected")
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    if parent.refresh_status != 204:
                        self.wfile.write(b'{"Error":"canary-jf-private-body"}')
                    return

                self.send_response(404)
                self.end_headers()

            def log_message(self, *_args):
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def test_end_to_end_reconcile_delivers_jellyfin_and_real_timeline_pii_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Default `reconcile_once()` runs C1+C2+C3 end-to-end against real loopback HTTP servers."""
    jf_server = _LocalJellyfinServer(title="Amber Horizon", year=2001)
    tl_server = _RealTimelineServer(tmp_path, monkeypatch)
    try:
        media_root, db_path, cfg, ctl = _setup_env(
            tmp_path, jellyfin_origin=jf_server.origin
        )
        _write_incoming_files(
            media_root,
            {
                "Amber.Horizon.2001.1080p.BluRay.mkv": b"amber-video-payload",
                "Amber.Horizon.2001.1080p.BluRay.en.srt": b"amber-en-sub",
            },
        )
        clock = _FakeClock()
        tl_client = TimelineClient(port=tl_server.port)
        jf_client = JellyfinClient(timeout=2.0)

        with caplog.at_level(logging.INFO, logger="nm_core.media"):
            # Scan 1: observe only — zero imports, zero deliveries.
            s1 = reconcile_once(
                config_loader=lambda: cfg,
                mount_guard_factory=ctl.factory,
                jellyfin_client=jf_client,
                timeline_client=tl_client,
                database=db_path,
                now_fn=clock,
                random_fn=lambda: 0.5,
            )
            assert s1.observing == 1
            assert s1.imported == 0
            assert s1.deliveries_succeeded == 0
            assert jf_server.refresh_paths == []
            assert tl_server.requests == []

            # Scan 2: import commits, then C3 delivers both Jellyfin refresh and timeline post!
            clock.advance(30)
            s2 = reconcile_once(
                config_loader=lambda: cfg,
                mount_guard_factory=ctl.factory,
                jellyfin_client=jf_client,
                timeline_client=tl_client,
                database=db_path,
                now_fn=clock,
                random_fn=lambda: 0.5,
            )
            assert s2.imported == 1
            assert s2.deliveries_succeeded == 2
            assert s2.deliveries_retried == 0

            # Scan 3: steady state — zero duplicate refreshes or posts.
            clock.advance(60)
            s3 = reconcile_once(
                config_loader=lambda: cfg,
                mount_guard_factory=ctl.factory,
                jellyfin_client=jf_client,
                timeline_client=tl_client,
                database=db_path,
                now_fn=clock,
                random_fn=lambda: 0.5,
            )
            assert s3.deliveries_succeeded == 0
            assert s3.deliveries_retried == 0

        # Verify Jellyfin refresh contract.
        assert jf_server.refresh_paths == ["/Library/Refresh"]
        assert jf_server.refresh_headers == [f'MediaBrowser Token="{TEST_API_KEY}"']

        # Verify exact import & outbox DB state.
        with closing(sqlite3.connect(db_path)) as conn:
            imp_id = conn.execute("SELECT id FROM imports").fetchone()[0]
        outboxes = {
            o.kind: o for o in storage.list_delivery_outbox(imp_id, database=db_path)
        }
        assert set(outboxes.keys()) == {"jellyfin_refresh", "timeline_post"}
        for rec in outboxes.values():
            assert rec.state == "delivered"
            assert rec.attempts == 1
            assert rec.last_error_code is None
            assert rec.delivered_at is not None

        # Verify real timeline post & activity event: exact fixed PII-free line, slice-A key, author.
        assert len(tl_server.requests) == 1
        req_path, req_payload, req_author = tl_server.requests[0]
        assert req_path == "/timeline/api/posts"
        assert req_author == TIMELINE_AUTHOR
        assert req_payload == {
            "profile": TIMELINE_PROFILE,
            "body": TIMELINE_IMPORT_BODY,
            "idempotency_key": imp_id,
        }
        posts = timeline_storage.list_posts(profile=TIMELINE_PROFILE).posts
        assert len(posts) == 1
        assert posts[0].id == imp_id
        assert posts[0].body == TIMELINE_IMPORT_BODY
        assert "\n" not in posts[0].body
        events = timeline_storage.list_activity_events(after=0, limit=50).events
        assert len(events) == 1
        assert events[0].object_id == imp_id
        assert events[0].author.name == TIMELINE_AUTHOR

        # Privacy check: zero title/filename/path/provider/volume/user/secret in timeline or logs!
        for canary in (
            "Amber Horizon",
            "Amber.Horizon",
            "2001",
            "BluRay",
            "tmdb-canary-4242",
            TEST_UUID,
            TEST_API_KEY,
            TEST_WEB_URL,
            str(media_root),
            jf_server.origin,
        ):
            assert canary not in posts[0].body
            assert canary not in caplog.text
    finally:
        jf_server.close()
        tl_server.close()


def test_delivery_never_runs_before_import_commit(tmp_path: Path):
    """A crash before `commit_import_published` emits zero outboxes and zero remote deliveries."""
    media_root, db_path, cfg, ctl = _setup_env(tmp_path)
    _write_incoming_files(
        media_root,
        {"Glass.Harbor.2014.mkv": b"glass-harbor-video"},
    )
    clock = _FakeClock()
    jf = _StubJellyfin(
        search_responses={
            ("Glass Harbor", 2014): JellyfinSearchResult(
                ok=True,
                items=(
                    JellyfinMovieMatch(
                        title="Glass Harbor",
                        year=2014,
                        provider_kind="tmdb",
                        provider_id="777",
                    ),
                ),
            )
        }
    )
    tl = _StubTimeline()

    # Scan 1: observe.
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        timeline_client=tl,
        database=db_path,
        now_fn=clock,
    )
    clock.advance(30)

    def crash_before_commit(stage: str, _cid: str, _detail: str | None) -> None:
        if stage == "before_db_final_commit":
            raise _SimulatedCrash("stop before import commit")

    with pytest.raises(_SimulatedCrash):
        reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf,
            timeline_client=tl,
            database=db_path,
            now_fn=clock,
            on_transition=crash_before_commit,
        )

    # Zero imports, zero outboxes, zero remote deliveries before import commit.
    assert jf.refresh_calls == 0
    assert tl.keys == []
    assert storage.list_pending_outbox_items(database=db_path) == ()
    direct = deliver_pending_outboxes(
        cfg,
        now_dt=clock(),
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        timeline_client=tl,
        database=db_path,
    )
    assert direct.attempted == 0
    assert jf.refresh_calls == 0
    assert tl.keys == []

    # Recovery commits the import AND delivers both outboxes.
    clock.advance(60)
    recovered = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        timeline_client=tl,
        database=db_path,
        now_fn=clock,
    )
    assert recovered.imported == 1
    assert recovered.deliveries_succeeded == 2
    assert jf.refresh_calls == 1
    assert len(tl.keys) == 1


@pytest.mark.parametrize(
    "tamper_kind,expected_error",
    [
        ("missing_folder", "destination_mismatch"),
        ("symlink_folder", "destination_mismatch"),
        ("missing_subtitle", "destination_mismatch"),
        ("extra_file", "destination_mismatch"),
        ("symlink_member", "destination_mismatch"),
        ("inode_replaced", "destination_mismatch"),
        ("size_changed", "destination_mismatch"),
        ("mtime_changed", "destination_mismatch"),
        ("sha256_changed", "destination_mismatch"),
        ("kind_mismatch", "destination_mismatch"),
        ("mount_unavailable", "destination_mount_unavailable"),
    ],
)
def test_destination_verification_blocks_jellyfin_refresh_without_reversing_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper_kind: str,
    expected_error: str,
):
    """Before every Jellyfin refresh, destination member set/kind/stat/SHA-256/mount are verified."""
    media_root, db_path, cfg, ctl = _setup_env(tmp_path)
    cid, imp_id, clock = _import_movie_leaving_outboxes_pending(
        media_root, db_path, cfg, ctl
    )
    movie_dir = media_root / "Movies" / "Amber Horizon (2001)"
    video_path = movie_dir / "Amber Horizon (2001).mkv"
    en_sub = movie_dir / "Amber Horizon (2001).en.srt"

    if tamper_kind == "missing_folder":
        shutil.rmtree(movie_dir)
    elif tamper_kind == "symlink_folder":
        alt = tmp_path / "elsewhere_movie"
        shutil.move(str(movie_dir), str(alt))
        os.symlink(alt, movie_dir)
    elif tamper_kind == "missing_subtitle":
        en_sub.unlink()
    elif tamper_kind == "extra_file":
        (movie_dir / "unexpected.nfo").write_bytes(b"extra")
    elif tamper_kind == "symlink_member":
        alt_sub = tmp_path / "alt.srt"
        alt_sub.write_bytes(en_sub.read_bytes())
        en_sub.unlink()
        os.symlink(alt_sub, en_sub)
    elif tamper_kind == "inode_replaced":
        orig_stat = os.lstat(video_path)
        orig_bytes = video_path.read_bytes()
        replacement = tmp_path / "replacement.mkv"
        replacement.write_bytes(orig_bytes)
        os.utime(replacement, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        os.replace(replacement, video_path)
        assert os.lstat(video_path).st_ino != orig_stat.st_ino
    elif tamper_kind == "size_changed":
        with open(en_sub, "ab") as fh:
            fh.write(b"extra-bytes")
    elif tamper_kind == "mtime_changed":
        orig_stat = os.lstat(video_path)
        os.utime(
            video_path,
            ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns + 5_000_000_000),
        )
    elif tamper_kind == "sha256_changed":
        # Overwrite same inode, exact same byte length, and restore exact original mtime_ns!
        orig_stat = os.lstat(video_path)
        orig_bytes = video_path.read_bytes()
        altered = bytes([orig_bytes[0] ^ 0xFF]) + orig_bytes[1:]
        assert len(altered) == len(orig_bytes)
        with open(video_path, "r+b") as fh:
            fh.write(altered)
        os.utime(video_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        new_stat = os.lstat(video_path)
        assert (new_stat.st_ino, new_stat.st_size, new_stat.st_mtime_ns) == (
            orig_stat.st_ino,
            orig_stat.st_size,
            orig_stat.st_mtime_ns,
        )
    elif tamper_kind == "kind_mismatch":
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE candidate_files SET kind = 'subtitle' "
                "WHERE candidate_id = ? AND dest_basename = 'Amber Horizon (2001).mkv'",
                (cid,),
            )
            conn.commit()
    elif tamper_kind == "mount_unavailable":
        ctl.mounted = False

    # Prove C3 delivery performs ZERO filesystem mutations.
    violations = _install_no_fs_mutation_guards(monkeypatch)
    jf = _StubJellyfin()
    tl = _StubTimeline()

    summary = deliver_pending_outboxes(
        cfg,
        now_dt=clock(),
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        timeline_client=tl,
        random_fn=lambda: 0.5,
        database=db_path,
    )
    assert violations == []
    assert jf.refresh_calls == 0
    assert tl.keys == [imp_id]
    assert summary.delivered == 1
    assert summary.retried == 1
    assert summary.jellyfin_delivered == 0
    assert summary.timeline_delivered == 1

    # Import stays committed; Jellyfin outbox is pending with bounded error; timeline delivered!
    cand = storage.get_candidate(cid, database=db_path)
    assert cand.state == "imported"
    assert cand.location == "movies"
    assert storage.get_import_by_candidate(cid, database=db_path) is not None

    outboxes = {
        o.kind: o for o in storage.list_delivery_outbox(imp_id, database=db_path)
    }
    assert outboxes["timeline_post"].state == "delivered"
    assert outboxes["timeline_post"].attempts == 1
    assert outboxes["jellyfin_refresh"].state == "pending"
    assert outboxes["jellyfin_refresh"].attempts == 1
    assert outboxes["jellyfin_refresh"].last_error_code == expected_error


def test_destination_reverified_before_each_retry_attempt(tmp_path: Path):
    """If attempt 1 fails remotely and destination later drifts, attempt 2 blocks refresh."""
    media_root, db_path, cfg, ctl = _setup_env(tmp_path)
    _cid, imp_id, clock = _import_movie_leaving_outboxes_pending(
        media_root, db_path, cfg, ctl
    )
    jf = _StubJellyfin(
        refresh_result=JellyfinRefreshResult(ok=False, reason="jellyfin_http_error")
    )
    tl = _StubTimeline()

    # Attempt 1: destination intact, remote Jellyfin returns 500 -> called once, retried.
    s1 = deliver_pending_outboxes(
        cfg,
        now_dt=clock(),
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        timeline_client=tl,
        random_fn=lambda: 0.5,
        database=db_path,
    )
    assert s1.retried == 1
    assert jf.refresh_calls == 1

    # Now Jellyfin recovers, BUT destination tree gets an unexpected file before retry #2!
    jf.refresh_result = JellyfinRefreshResult(ok=True, reason=None)
    extra = media_root / "Movies" / "Amber Horizon (2001)" / "stray.txt"
    extra.write_bytes(b"stray")

    clock.advance(INITIAL_RETRY_DELAY_SECONDS)
    s2 = deliver_pending_outboxes(
        cfg,
        now_dt=clock(),
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        timeline_client=tl,
        random_fn=lambda: 0.5,
        database=db_path,
    )
    assert s2.retried == 1
    assert jf.refresh_calls == 1  # NOT called on attempt 2!
    jf_row = {
        o.kind: o for o in storage.list_delivery_outbox(imp_id, database=db_path)
    }["jellyfin_refresh"]
    assert jf_row.attempts == 2
    assert jf_row.last_error_code == "destination_mismatch"


def test_timeline_accepted_then_disconnected_retry_is_idempotent_with_real_timeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """When timeline accepts a post then drops the connection, retry replays HTTP 200 with 1 post."""
    tl_server = _RealTimelineServer(tmp_path, monkeypatch)
    try:
        media_root, db_path, cfg, ctl = _setup_env(tmp_path)
        cid, imp_id, clock = _import_movie_leaving_outboxes_pending(
            media_root, db_path, cfg, ctl
        )
        jf = _StubJellyfin()
        tl_server.drop_after_accept_once = True

        # Attempt 1: real timeline inserts post & event, then drops TCP before HTTP response.
        s1 = deliver_pending_outboxes(
            cfg,
            now_dt=clock(),
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf,
            timeline_client=TimelineClient(port=tl_server.port),
            random_fn=lambda: 0.5,
            database=db_path,
        )
        assert s1.jellyfin_delivered == 1
        assert s1.timeline_delivered == 0
        assert s1.retried == 1

        outboxes_1 = {
            o.kind: o for o in storage.list_delivery_outbox(imp_id, database=db_path)
        }
        assert outboxes_1["jellyfin_refresh"].state == "delivered"
        assert outboxes_1["jellyfin_refresh"].attempts == 1
        assert outboxes_1["timeline_post"].state == "pending"
        assert outboxes_1["timeline_post"].attempts == 1
        assert outboxes_1["timeline_post"].last_error_code == "timeline_unreachable"
        assert len(timeline_storage.list_posts(profile=TIMELINE_PROFILE).posts) == 1

        # Simulate process restart with a fresh TimelineClient after backoff expires.
        clock.advance(INITIAL_RETRY_DELAY_SECONDS)
        s2 = deliver_pending_outboxes(
            cfg,
            now_dt=clock(),
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf,
            timeline_client=TimelineClient(port=tl_server.port),
            random_fn=lambda: 0.5,
            database=db_path,
        )
        assert s2.attempted == 1
        assert s2.timeline_delivered == 1
        assert s2.retried == 0
        assert jf.refresh_calls == 1  # Jellyfin not re-triggered!

        # Timeline still has EXACTLY 1 post and 1 activity event; outbox is delivered!
        posts = timeline_storage.list_posts(profile=TIMELINE_PROFILE).posts
        assert len(posts) == 1
        assert posts[0].id == imp_id
        assert posts[0].body == TIMELINE_IMPORT_BODY
        events = timeline_storage.list_activity_events(after=0, limit=50).events
        assert len(events) == 1
        assert events[0].object_id == imp_id

        outboxes_2 = {
            o.kind: o for o in storage.list_delivery_outbox(imp_id, database=db_path)
        }
        assert outboxes_2["timeline_post"].state == "delivered"
        assert outboxes_2["timeline_post"].attempts == 2
        assert outboxes_2["timeline_post"].last_error_code is None
        assert storage.get_candidate(cid, database=db_path).state == "imported"
    finally:
        tl_server.close()


def test_jellyfin_refresh_and_timeline_http_adapters_security_and_errors(
    monkeypatch: pytest.MonkeyPatch,
):
    """Both loopback adapters ignore env proxies, reject redirects, enforce timeouts, and bound errors."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    jf_server = _LocalJellyfinServer(title="Dummy", year=2001)
    tl_mode: dict[str, Any] = {"status": 201, "body": b"", "delay": 0.0}

    class TimelineStubHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if tl_mode["delay"]:
                time.sleep(tl_mode["delay"])
            self.send_response(tl_mode["status"])
            if 300 <= tl_mode["status"] < 400:
                self.send_header("Location", "http://127.0.0.1:9/redirected")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(tl_mode["body"])

        def log_message(self, *_args):
            return

    tl_http = HTTPServer(("127.0.0.1", 0), TimelineStubHandler)
    tl_port = int(tl_http.server_address[1])
    tl_thread = threading.Thread(target=tl_http.serve_forever, daemon=True)
    tl_thread.start()

    try:
        cfg = load_config(
            {
                ENV_JELLYFIN_API_ORIGIN: jf_server.origin,
                ENV_JELLYFIN_API_KEY: TEST_API_KEY,
            }
        )
        jf = JellyfinClient(timeout=0.25)

        for ok_status in (204, 200, 202):
            jf_server.refresh_status = ok_status
            assert jf.refresh_library(cfg) == JellyfinRefreshResult(
                ok=True, reason=None
            )

        jf_server.refresh_status = 401
        assert jf.refresh_library(cfg) == JellyfinRefreshResult(
            ok=False, reason="jellyfin_auth_failed"
        )
        jf_server.refresh_status = 302
        assert jf.refresh_library(cfg) == JellyfinRefreshResult(
            ok=False, reason="jellyfin_redirect_rejected"
        )
        jf_server.refresh_status = 500
        res_500 = jf.refresh_library(cfg)
        assert res_500 == JellyfinRefreshResult(ok=False, reason="jellyfin_http_error")
        assert "canary-jf-private-body" not in repr(res_500)
        jf_server.refresh_status = 204
        jf_server.refresh_delay = 0.5
        assert jf.refresh_library(cfg) == JellyfinRefreshResult(
            ok=False, reason="jellyfin_timeout"
        )
        jf_server.refresh_delay = 0.0

        # Missing Jellyfin key fails closed without network call.
        missing_key_cfg = load_config({ENV_JELLYFIN_API_ORIGIN: jf_server.origin})
        assert jf.refresh_library(missing_key_cfg) == JellyfinRefreshResult(
            ok=False, reason="jellyfin_api_key_missing"
        )

        # Timeline HTTP status matrix + receipt validation + manifest validation.
        tl = TimelineClient(port=tl_port, timeout=0.25)
        key = "a" * 32
        tl_mode["status"] = 201
        tl_mode["body"] = json.dumps({"id": key}).encode("utf-8")
        assert tl.post_movie_imported(idempotency_key=key) == TimelinePostResult(
            ok=True, replayed=False, reason=None
        )
        tl_mode["status"] = 200
        assert tl.post_movie_imported(idempotency_key=key) == TimelinePostResult(
            ok=True, replayed=True, reason=None
        )

        for status, expected_reason in (
            (302, "timeline_redirect_rejected"),
            (401, "timeline_auth_failed"),
            (404, "timeline_not_found"),
            (409, "timeline_idempotency_conflict"),
            (422, "timeline_rejected"),
            (503, "timeline_http_error"),
        ):
            tl_mode["status"] = status
            tl_mode["body"] = b'{"detail":"canary-tl-private-body"}'
            res = tl.post_movie_imported(idempotency_key=key)
            assert res == TimelinePostResult(
                ok=False, replayed=False, reason=expected_reason
            )
            assert "canary-tl-private-body" not in repr(res)

        # Mismatched response id and oversized body fail safely.
        tl_mode["status"] = 201
        tl_mode["body"] = json.dumps({"id": "b" * 32}).encode("utf-8")
        assert tl.post_movie_imported(idempotency_key=key) == TimelinePostResult(
            ok=False, reason="timeline_invalid_response"
        )
        tl_mode["body"] = b"x" * (64 * 1024 + 5)
        assert tl.post_movie_imported(idempotency_key=key) == TimelinePostResult(
            ok=False, reason="timeline_response_too_large"
        )
        tl_mode["body"] = json.dumps({"id": key}).encode("utf-8")
        tl_mode["delay"] = 0.5
        assert tl.post_movie_imported(idempotency_key=key) == TimelinePostResult(
            ok=False, reason="timeline_timeout"
        )

        # Default manifest discovery resolves local loopback timeline service.
        assert TimelineClient()._resolve_target() == (8108, "/timeline/api/posts", None)

        # Non-loopback or missing timeline manifest fails closed.
        missing_tl = TimelineClient(manifest_loader=lambda: None)
        assert missing_tl.post_movie_imported(idempotency_key=key) == (
            TimelinePostResult(ok=False, reason="timeline_not_configured")
        )
        bad_host_manifest = SimpleNamespace(
            name="timeline",
            route="/timeline",
            port=8108,
            host="0.0.0.0",
        )
        bad_host_tl = TimelineClient(manifest_loader=lambda: bad_host_manifest)  # type: ignore[arg-type,return-value]
        assert bad_host_tl.post_movie_imported(idempotency_key=key) == (
            TimelinePostResult(ok=False, reason="timeline_invalid_host")
        )
    finally:
        jf_server.close()
        tl_http.shutdown()
        tl_http.server_close()
        tl_thread.join(timeout=2)


def test_bounded_exponential_retry_separate_bookkeeping_restart_and_health_status(
    tmp_path: Path,
):
    """Deterministic exponential retry caps cleanly, survives restarts, and surfaces in health/status."""
    # Verify exact deterministic backoff curve and overflow safety.
    expected_mid = [30.0, 60.0, 120.0, 240.0, 480.0, 960.0, 1920.0, 3600.0, 3600.0]
    assert [
        compute_retry_delay_seconds(i + 1, random_fn=lambda: 0.5)
        for i in range(len(expected_mid))
    ] == expected_mid
    assert (
        compute_retry_delay_seconds(1, random_fn=lambda: 0.0)
        == INITIAL_RETRY_DELAY_SECONDS * 0.8
    )
    assert (
        compute_retry_delay_seconds(1, random_fn=lambda: 1.0)
        == INITIAL_RETRY_DELAY_SECONDS * 1.2
    )
    assert (
        compute_retry_delay_seconds(100_000, random_fn=lambda: 1.0)
        == MAX_RETRY_DELAY_SECONDS
    )

    media_root, db_path, cfg, ctl = _setup_env(tmp_path)
    cid, imp_id, clock = _import_movie_leaving_outboxes_pending(
        media_root, db_path, cfg, ctl
    )

    # Timeline succeeds immediately; Jellyfin stays down across 9 repeated retries & restarts!
    jf_down = _StubJellyfin(
        refresh_result=JellyfinRefreshResult(ok=False, reason="jellyfin_unreachable")
    )
    tl_ok = _StubTimeline()

    for idx, expected_delay in enumerate(expected_mid, start=1):
        # Fresh delivery call simulates process restart reading durable SQLite state.
        res = deliver_pending_outboxes(
            cfg,
            now_dt=clock(),
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf_down,
            timeline_client=tl_ok,
            random_fn=lambda: 0.5,
            database=db_path,
        )
        assert res.retried == 1
        assert res.timeline_delivered == (1 if idx == 1 else 0)
        assert res.jellyfin_delivered == 0

        outboxes = {
            o.kind: o for o in storage.list_delivery_outbox(imp_id, database=db_path)
        }
        assert outboxes["timeline_post"].state == "delivered"
        assert outboxes["timeline_post"].attempts == 1
        assert outboxes["jellyfin_refresh"].state == "pending"
        assert outboxes["jellyfin_refresh"].attempts == idx
        assert outboxes["jellyfin_refresh"].last_error_code == "jellyfin_unreachable"

        # Before next_attempt_at expires, reconciler/delivery defers cleanly without calling Jellyfin.
        calls_before = jf_down.refresh_calls
        clock.advance(expected_delay - 1.0)
        deferred = deliver_pending_outboxes(
            cfg,
            now_dt=clock(),
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf_down,
            timeline_client=tl_ok,
            random_fn=lambda: 0.5,
            database=db_path,
        )
        assert deferred.attempted == 0
        assert deferred.deferred == 1
        assert jf_down.refresh_calls == calls_before
        clock.advance(1.0)

    # After 9 repeated retries: candidate stays `imported`, and /healthz + /status show pending delivery!
    assert storage.get_candidate(cid, database=db_path).state == "imported"
    pending_row = {
        o.kind: o for o in storage.list_delivery_outbox(imp_id, database=db_path)
    }["jellyfin_refresh"]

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
        h = client.get("/media/healthz")
        assert h.status_code == 200
        assert h.headers["cache-control"] == "no-store"
        assert h.json()["readiness"] == "degraded"
        assert "delivery_pending" in h.json()["reasons"]

        s = client.get("/media/api/status")
        assert s.status_code == 200
        assert s.headers["cache-control"] == "no-store"
        sbody = s.json()
        assert sbody["readiness"] == "degraded"
        assert "delivery_pending" in sbody["reasons"]
        assert sbody["candidate_counts"]["imported"] == 1
        assert sbody["delivery"] == {
            "pending_count": 1,
            "oldest_pending_at": pending_row.next_attempt_at,
        }

    # Even while free space is below reserve, already-committed outbox drains once Jellyfin recovers!
    ctl.free_bytes = RESERVE_BYTES - 1
    jf_up = _StubJellyfin(refresh_result=JellyfinRefreshResult(ok=True, reason=None))
    recovered = deliver_pending_outboxes(
        cfg,
        now_dt=clock(),
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf_up,
        timeline_client=tl_ok,
        random_fn=lambda: 0.5,
        database=db_path,
    )
    assert recovered.jellyfin_delivered == 1
    assert recovered.retried == 0
    assert jf_up.refresh_calls == 1

    with TestClient(app) as client:
        assert client.get("/media/healthz").json()["readiness"] == "ready"
        assert client.get("/media/healthz").json()["reasons"] == []
        assert client.get("/media/api/status").json()["delivery"] == {
            "pending_count": 0,
            "oldest_pending_at": None,
        }


def test_crash_after_jellyfin_accept_before_db_commit_recovers_safely(tmp_path: Path):
    """If process crashes after Jellyfin accepts refresh before DB mark-delivered, restart converges."""
    media_root, db_path, cfg, ctl = _setup_env(tmp_path)
    _cid, imp_id, clock = _import_movie_leaving_outboxes_pending(
        media_root, db_path, cfg, ctl
    )
    jf = _StubJellyfin()
    tl = _StubTimeline()

    def crash_after_jf(stage: str, _imp: str, kind: str) -> None:
        if stage == "after_remote_accept" and kind == "jellyfin_refresh":
            raise _SimulatedCrash("crash right before mark_outbox_delivered")

    with pytest.raises(_SimulatedCrash):
        deliver_pending_outboxes(
            cfg,
            now_dt=clock(),
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf,
            timeline_client=tl,
            database=db_path,
            on_delivery=crash_after_jf,
        )
    assert jf.refresh_calls == 1
    outboxes_mid = {
        o.kind: o for o in storage.list_delivery_outbox(imp_id, database=db_path)
    }
    assert outboxes_mid["jellyfin_refresh"].state == "pending"

    # Restart without crash: duplicate-safe Jellyfin refresh succeeds and timeline delivers once.
    res = deliver_pending_outboxes(
        cfg,
        now_dt=clock(),
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        timeline_client=tl,
        database=db_path,
    )
    assert res.delivered == 2
    assert jf.refresh_calls == 2
    assert tl.keys == [imp_id]
    assert all(
        o.state == "delivered"
        for o in storage.list_delivery_outbox(imp_id, database=db_path)
    )


def test_raw_exceptions_and_secrets_never_enter_db_api_or_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    """Raw adapter exceptions containing private canaries map to bounded codes with zero leakage."""
    media_root, db_path, cfg, ctl = _setup_env(tmp_path)
    _cid, imp_id, clock = _import_movie_leaving_outboxes_pending(
        media_root, db_path, cfg, ctl
    )

    secret_exc_msg = (
        f"boom token={TEST_API_KEY} uuid={TEST_UUID} root={media_root} "
        f"title=Amber Horizon url={TEST_WEB_URL} user=private-operator-canary"
    )
    jf_boom = _StubJellyfin(refresh_exception=RuntimeError(secret_exc_msg))
    tl_boom = _StubTimeline(exception=RuntimeError(secret_exc_msg))

    with caplog.at_level(logging.DEBUG, logger="nm_core.media"):
        res = deliver_pending_outboxes(
            cfg,
            now_dt=clock(),
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf_boom,
            timeline_client=tl_boom,
            random_fn=lambda: 0.5,
            database=db_path,
        )
    assert res.retried == 2

    outboxes = storage.list_delivery_outbox(imp_id, database=db_path)
    assert all(o.last_error_code == "delivery_error" for o in outboxes)

    # Storage boundary itself refuses arbitrary/raw error strings.
    with pytest.raises(ValidationError) as exc_info:
        storage.record_outbox_retry(
            imp_id,
            "timeline_post",
            next_attempt_at="2026-06-01T12:05:00.000000Z",
            error_code=secret_exc_msg,
            database=db_path,
        )
    assert exc_info.value.code == "invalid_outbox_error_code"

    # Double-delivery CAS guard rejects marking an already delivered row again.
    storage.mark_outbox_delivered(
        imp_id,
        "timeline_post",
        now="2026-06-01T12:01:00.000000Z",
        database=db_path,
    )
    with pytest.raises(ConflictError) as conflict_info:
        storage.mark_outbox_delivered(
            imp_id,
            "timeline_post",
            now="2026-06-01T12:02:00.000000Z",
            database=db_path,
        )
    assert conflict_info.value.code == "outbox_already_delivered"

    # Check API responses and logs contain zero secret/path/title/user canaries.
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
        health_text = client.get("/media/healthz").text
        status_text = client.get("/media/api/status").text

    for canary in (
        TEST_API_KEY,
        TEST_UUID,
        str(media_root),
        "Amber Horizon",
        "private-operator-canary",
    ):
        assert canary not in caplog.text
        assert canary not in health_text
        assert canary not in status_text
    assert TEST_WEB_URL not in caplog.text
    assert TEST_WEB_URL not in health_text

    # Public export surface and v1 schema table set remain unchanged (rollback compatible).
    assert set(nm_svc_media.__all__) == {
        "C2Summary",
        "JellyfinClient",
        "MediaConfig",
        "MediaFilesystem",
        "MountGuard",
        "PosixMediaFilesystem",
        "ReconcileSummary",
        "execute_c2_plans",
        "load_config",
        "reconcile_once",
    }
    assert storage.V1_TABLES == frozenset(
        {
            "candidates",
            "candidate_files",
            "import_plans",
            "imports",
            "delivery_outbox",
            "web_uploads",
            "media_links",
            "media_removals",
            "media_removal_members",
            "library_dirty",
        }
    )
