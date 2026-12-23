"""Focused tests for the served nm-timeline stdlib CLI, asset serving, and E2E writes."""

import ast
import importlib.machinery
import importlib.util
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
import unittest
from collections import deque
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener

import pytest
import uvicorn
from nm_core.config import log_dir
from nm_core.db import connect
from nm_core.manifest import LOOPBACK, discover
from nm_platform.scratch import scratch_gateway
from nm_svc_timeline.app import app

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "web/public/timeline/cli"
STAMP = "2026-12-01T12:00:00.123456Z"
POST_ID = "a" * 32
PARENT_ID = "b" * 32
AVATAR_ID = "c" * 32

PROFILE_BODY = {
    "handle": "alpha",
    "display_name": "Alpha Bot",
    "bio": "status updates",
    "avatar_artifact_id": AVATAR_ID,
    "avatar_url": f"/artifacts/api/files/{AVATAR_ID}/raw",
    "version": 1,
    "created_at": STAMP,
    "updated_at": STAMP,
}

POST_BODY = {
    "id": POST_ID,
    "profile": {
        "handle": "alpha",
        "display_name": "Alpha Bot",
        "avatar_artifact_id": AVATAR_ID,
        "avatar_url": f"/artifacts/api/files/{AVATAR_ID}/raw",
    },
    "body": "deployed slice 2",
    "links": ["https://example.invalid/pr/2"],
    "media": [],
    "reply_to": None,
    "created_at": STAMP,
}

PARENT_BODY = {
    **POST_BODY,
    "id": PARENT_ID,
    "body": "parent post",
    "links": [],
}


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader("timeline_cli", str(CLI))
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader)
    )
    loader.exec_module(module)
    return module


@pytest.fixture
def fake(tmp_path):
    replies: deque[tuple[int | None, bytes | dict | None, dict[str, str]]] = deque()
    requests: list[tuple[str, str, str | None, str | None, dict | bytes | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            content_type = self.headers.get("Content-Type")
            if raw and (content_type or "").startswith("application/json"):
                parsed: dict | bytes | None = json.loads(raw)
            else:
                parsed = raw if raw else None
            requests.append(
                (
                    self.command,
                    self.path,
                    self.headers.get("X-Neenmachine-Author"),
                    content_type,
                    parsed,
                )
            )
            status, body, headers = replies.popleft() if replies else (500, None, {})
            if status is None:
                return
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            if "Content-Type" not in headers and body is not None:
                self.send_header("Content-Type", "application/json")
            self.end_headers()
            if body is not None:
                self.wfile.write(
                    body if isinstance(body, bytes) else json.dumps(body).encode()
                )

        do_GET = do_POST = do_PUT = handle_request

        def log_message(self, *args):
            pass

    with HTTPServer((LOOPBACK, 0), Handler) as httpd:
        origin = f"http://{LOOPBACK}:{httpd.server_port}"
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"NM_TIMELINE_SERVER", "NM_TIMELINE_AUTHOR"}
        }
        base_env.update(HOME=str(tmp_path), no_proxy="*")
        worker = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def reply(body=None, status=200, **headers):
            replies.append((status, body, headers))

        def run(
            *args,
            flags=None,
            env=None,
            stdin="",
            script=CLI,
        ):
            cmd = [
                sys.executable,
                "-I",
                "-S",
                str(script),
                *(flags if flags is not None else ["--server", origin, "--json"]),
                *args,
            ]
            return subprocess.run(
                cmd,
                check=False,
                env={**base_env, **(env or {})},
                cwd=tmp_path,
                capture_output=True,
                input=stdin,
                text=True,
                timeout=6,
            )

        try:
            yield origin, requests, reply, run, tmp_path
        finally:
            httpd.shutdown()
            worker.join(3)


def test_served_cli_stdlib_only_executable_and_no_defaults():
    source = CLI.read_text(encoding="utf-8")
    assert source.startswith("#!/usr/bin/env python3\n")
    assert CLI.stat().st_mode & stat.S_IXUSR

    tree = ast.parse(source, filename=str(CLI))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])
    assert imports <= sys.stdlib_module_names

    # Served source must contain no private host or author defaults.
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if text.startswith(("http://", "https://")):
                assert "<machine>.<tailnet>.ts.net" in text, (
                    f"unexpected literal URL in CLI: {text}"
                )
    assert "neenerweener" not in source


def test_config_permissions_atomic_replace_and_precedence(fake):
    origin, requests, reply, run, tmp_path = fake
    config = tmp_path / ".config/nm-timeline/config.json"

    # Pre-seed a wider-permission, corrupted file; configure must atomically replace with 0600.
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("{corrupt", encoding="utf-8")
    config.chmod(0o644)

    configured = run("configure", origin, flags=["--json"])
    assert configured.returncode == 0, configured.stderr
    assert json.loads(configured.stdout) == {"configured": origin}
    assert config.stat().st_mode & 0o777 == 0o600
    assert json.loads(config.read_text(encoding="utf-8")) == {"server": origin}
    assert list(config.parent.iterdir()) == [config]

    # Server precedence: config -> NM_TIMELINE_SERVER -> --server.
    reply({"posts": [], "next_cursor": None})
    from_cfg = run("list", flags=["--json"])
    assert from_cfg.returncode == 0, from_cfg.stderr
    assert len(requests) == 1

    # Invalid NM_TIMELINE_SERVER overrides valid config and fails locally without a request.
    bad_env = run(
        "list",
        flags=["--json"],
        env={"NM_TIMELINE_SERVER": "http://remote.example.invalid"},
    )
    assert bad_env.returncode == 2
    assert json.loads(bad_env.stdout)["code"] == "invalid_server"
    assert len(requests) == 1

    # --server overrides invalid NM_TIMELINE_SERVER.
    reply({"posts": [], "next_cursor": None})
    from_flag = run(
        "list",
        flags=["--server", origin, "--json"],
        env={"NM_TIMELINE_SERVER": "http://remote.example.invalid"},
    )
    assert from_flag.returncode == 0, from_flag.stderr
    assert len(requests) == 2

    # Author precedence: --as > NM_TIMELINE_AUTHOR > omitted header so Serve login can win.
    for flags, env, expected_author in [
        (
            ["--server", origin, "--json", "--as", "from_flag"],
            {"NM_TIMELINE_AUTHOR": "from_env"},
            "from_flag",
        ),
        (
            ["--server", origin, "--json"],
            {"NM_TIMELINE_AUTHOR": "from_env"},
            "from_env",
        ),
        (["--server", origin, "--json"], {}, None),
        (["--server", origin, "--json"], {"NM_TIMELINE_AUTHOR": ""}, None),
    ]:
        reply(PROFILE_BODY, status=201)
        proc = run(
            "profile",
            "put",
            "alpha",
            "--display-name",
            "Alpha Bot",
            flags=flags,
            env=env,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert requests[-1][2] == expected_author

    # Unconfigured server without env or flag fails cleanly.
    config.unlink()
    missing = run("list", flags=["--json"])
    assert missing.returncode == 2
    assert json.loads(missing.stdout)["code"] == "missing_server"


def test_origin_validation_rejects_non_loopback_http_and_bad_urls():
    cli = _load_cli_module()
    for good, expected in [
        ("https://machine.example.invalid", "https://machine.example.invalid"),
        (
            "https://machine.example.invalid:8443/",
            "https://machine.example.invalid:8443",
        ),
        ("http://localhost:8080", "http://localhost:8080"),
        ("http://127.0.0.1:8080/", "http://127.0.0.1:8080"),
        ("http://[::1]:8080", "http://[::1]:8080"),
    ]:
        assert cli.origin(good) == expected

    for bad in [
        "",
        "http://example.invalid",
        "http://127.0.0.1.evil.invalid:8080",
        "http://localhost.evil.invalid:8080",
        "ftp://localhost:8080",
        "https://user:pass@example.invalid",
        "https://user@example.invalid",
        "https://example.invalid/timeline",
        "https://example.invalid?a=1",
        "https://example.invalid#frag",
        "https://example.invalid:99999",
        "https://example.invalid:0",
        "https://example.invalid\\evil",
        "https://example.invalid\n",
    ]:
        with pytest.raises(cli.Failure) as exc:
            cli.origin(bad)
        assert exc.value.exit_code == 2
        assert exc.value.error["code"] == "invalid_server"


def test_redirects_rejected_without_following_and_loopback_bypasses_proxy(fake):
    origin, _requests, reply, run, _ = fake
    target_hits: list[str] = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"posts": [], "next_cursor": None}).encode())

        do_POST = do_GET

        def log_message(self, *args):
            pass

    with HTTPServer((LOOPBACK, 0), TargetHandler) as target:
        target_url = f"http://{LOOPBACK}:{target.server_port}/timeline/api/posts"
        worker = Thread(target=target.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            for status in (301, 302, 307, 308):
                reply(
                    b"<html>redirect secret</html>", status=status, Location=target_url
                )
                proc = run(
                    "post",
                    "--profile",
                    "alpha",
                    "--text",
                    "hello",
                    flags=["--server", origin, "--as", "bot", "--json"],
                )
                assert proc.returncode == 6
                err = json.loads(proc.stdout)
                assert err["code"] == "redirect_rejected"
                assert err["status"] == status
                assert "redirect secret" not in proc.stdout
                assert target_url not in proc.stdout
            assert target_hits == []
        finally:
            target.shutdown()
            worker.join(3)

    # Loopback HTTP must go direct even when HTTP_PROXY points elsewhere.
    reply({"posts": [], "next_cursor": None})
    direct = run(
        "list",
        flags=["--server", origin, "--json"],
        env={
            "HTTP_PROXY": "http://127.0.0.1:1",
            "http_proxy": "http://127.0.0.1:1",
            "no_proxy": "",
        },
    )
    assert direct.returncode == 0, direct.stdout + direct.stderr


def test_bounds_timeouts_and_safe_error_responses(fake):
    _origin, requests, reply, run, tmp_path = fake

    # Oversize request body is rejected locally without touching the network.
    big_file = tmp_path / "big.txt"
    big_file.write_text("x" * (65 * 1024), encoding="utf-8")
    too_big_file = run("post", "--profile", "alpha", "--text-file", str(big_file))
    assert too_big_file.returncode == 2
    assert json.loads(too_big_file.stdout)["code"] == "invalid_text_file"
    assert requests == []

    # Oversize response body (> 1 MiB) fails cleanly with invalid_response (exit 6).
    reply(b"{" + b" " * (1_048_576 + 16) + b"}")
    too_big_resp = run("list")
    assert too_big_resp.returncode == 6
    assert json.loads(too_big_resp.stdout)["code"] == "invalid_response"

    # Error responses: fixed exit classes, bounded error body, never leak raw HTML or control chars.
    for status, body, exit_code, expected_code in [
        (403, {"detail": "Cross-origin mutation denied"}, 5, "http_error"),
        (
            404,
            {"code": "post_not_found", "detail": "post was not found."},
            3,
            "post_not_found",
        ),
        (
            409,
            {
                "code": "stale_update",
                "detail": "stale version",
                "current": PROFILE_BODY,
            },
            4,
            "stale_update",
        ),
        (
            422,
            {"code": "invalid_request", "detail": "body: too long"},
            1,
            "invalid_request",
        ),
        (502, b"<html>private gateway secret</html>" * 5000, 6, "http_error"),
        (422, {"code": "bad\x1b[31m", "detail": "escape\x1b[31mseq"}, 1, "http_error"),
    ]:
        reply(body, status=status)
        proc = run("show", POST_ID)
        assert proc.returncode == exit_code, proc.stdout + proc.stderr
        parsed = json.loads(proc.stdout)
        assert (parsed["ok"], parsed["status"], parsed["code"]) == (
            False,
            status,
            expected_code,
        )
        assert "private gateway secret" not in proc.stdout
        assert "\x1b" not in proc.stdout
        if status == 409:
            assert parsed["current"] == PROFILE_BODY

    # Timeout bound tested directly on TimelineClient with a silent server socket.
    cli = _load_cli_module()
    with socket.socket() as listener:
        listener.bind((LOOPBACK, 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        accepted: list[socket.socket] = []

        def hold():
            conn, _ = listener.accept()
            accepted.append(conn)
            time.sleep(0.6)
            conn.close()

        holder = Thread(target=hold, daemon=True)
        holder.start()
        client = cli.TimelineClient(f"http://{LOOPBACK}:{port}", None, timeout=0.15)
        with pytest.raises(cli.Failure) as exc:
            client.request("GET", "/posts")
        assert exc.value.exit_code == 6
        assert exc.value.error["code"] == "unreachable"
        holder.join(2)


def test_commands_and_human_output(fake):
    origin, requests, reply, run, _tmp_path = fake

    # profile put
    reply(PROFILE_BODY, status=201)
    put = run(
        "profile",
        "put",
        "alpha",
        "--display-name",
        "Alpha Bot",
        "--bio",
        "status updates",
        "--avatar-artifact",
        AVATAR_ID,
        "--expected-version",
        "1",
        flags=["--server", origin, "--as", "op"],
    )
    assert put.returncode == 0, put.stderr
    assert "@alpha  Alpha Bot  v1\nstatus updates\n" == put.stdout
    assert requests[-1] == (
        "PUT",
        "/timeline/api/profiles/alpha",
        "op",
        "application/json",
        {
            "display_name": "Alpha Bot",
            "bio": "status updates",
            "avatar_artifact_id": AVATAR_ID,
            "expected_version": 1,
        },
    )

    # post via --text-file - (stdin) with repeatable --link and --reply-to
    reply(POST_BODY, status=201)
    posted = run(
        "post",
        "--profile",
        "alpha",
        "--text-file",
        "-",
        "--link",
        "https://example.invalid/pr/2",
        "--link",
        "https://example.invalid/pr/3",
        "--reply-to",
        PARENT_ID,
        stdin="deployed slice 2",
        flags=["--server", origin, "--as", "bot", "--json"],
    )
    assert posted.returncode == 0, posted.stderr
    assert json.loads(posted.stdout) == POST_BODY
    assert requests[-1] == (
        "POST",
        "/timeline/api/posts",
        "bot",
        "application/json",
        {
            "profile": "alpha",
            "body": "deployed slice 2",
            "links": [
                "https://example.invalid/pr/2",
                "https://example.invalid/pr/3",
            ],
            "reply_to": PARENT_ID,
        },
    )

    # show (human mode with parent + reply)
    reply(
        {
            "post": POST_BODY,
            "parent": PARENT_BODY,
            "replies": [
                {**POST_BODY, "id": "d" * 32, "body": "nice work", "links": []}
            ],
            "reply_count": 1,
        }
    )
    shown = run("show", POST_ID, flags=["--server", origin])
    assert shown.returncode == 0, shown.stderr
    assert "parent:" in shown.stdout
    assert "deployed slice 2" in shown.stdout
    assert "replies (1):" in shown.stdout
    assert "nice work" in shown.stdout
    assert requests[-1] == ("GET", f"/timeline/api/posts/{POST_ID}", None, None, None)

    # list (human mode with next_cursor and empty feed)
    reply({"posts": [POST_BODY], "next_cursor": "djE6MQ"})
    listed = run(
        "list",
        "--profile",
        "alpha",
        "--before",
        "djE6NQ",
        "--limit",
        "10",
        flags=["--server", origin],
    )
    assert listed.returncode == 0, listed.stderr
    assert "more: repeat with --before djE6MQ" in listed.stdout
    assert requests[-1] == (
        "GET",
        "/timeline/api/posts?profile=alpha&before=djE6NQ&limit=10",
        None,
        None,
        None,
    )

    reply({"posts": [], "next_cursor": None})
    empty = run("list", flags=["--server", origin])
    assert empty.returncode == 0
    assert empty.stdout == "no posts yet\n"

    # Mutually exclusive --text and --text-file rejected locally.
    bad = run("post", "--profile", "alpha", "--text", "a", "--text-file", "-")
    assert bad.returncode == 2
    assert json.loads(bad.stdout)["code"] == "usage"


@unittest.skipUnless(shutil.which("caddy"), "requires the Caddy binary")
def test_exact_timeline_cli_path_beats_spa_fallback(tmp_path):
    dist = tmp_path / "web/dist"
    (dist / "timeline").mkdir(parents=True)
    script = CLI.read_bytes()
    (dist / "timeline/cli").write_bytes(script)
    html = b"<!doctype html><title>SPA fallback</title>"
    (dist / "index.html").write_bytes(html)
    opener = build_opener(ProxyHandler({}))
    with (
        patch.dict(os.environ, {"NM_PAGES_ORIGIN": "https://example.test:10000"}),
        scratch_gateway(discover(ROOT), tmp_path) as gateway,
    ):
        base = f"http://{LOOPBACK}:{gateway.port}/timeline"
        with opener.open(base + "/cli", timeout=2) as response:
            assert response.status == 200
            assert response.headers.get_content_type() != "text/html"
            body = response.read()
        assert body.startswith(b"#!/usr/bin/env python3\n")
        assert body == script
        with opener.open(base, timeout=2) as response:
            assert response.headers.get_content_type() == "text/html"
            assert response.read() == html


def test_end_to_end_cli_against_scratch_timeline_service(tmp_path):
    # Copy CLI outside workspace to verify standalone execution with python3 -I -S.
    copied_cli = tmp_path / "nm-timeline"
    shutil.copy2(CLI, copied_cli)
    home = tmp_path / "home"
    home.mkdir()
    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"NM_TIMELINE_SERVER", "NM_TIMELINE_AUTHOR"}
    }
    base_env.update(HOME=str(home), no_proxy="*")

    sock = socket.socket()
    sock.bind((LOOPBACK, 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "no startup"
            time.sleep(0.02)
        origin = f"http://{LOOPBACK}:{sock.getsockname()[1]}"

        def run_cli(*args, code=0, env=None):
            proc = subprocess.run(
                [sys.executable, "-I", "-S", str(copied_cli), *args],
                env={**base_env, **(env or {})},
                cwd=home,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert proc.returncode == code, proc.stdout + proc.stderr
            return json.loads(proc.stdout)

        # 1. Configure saved origin.
        assert run_cli("--json", "configure", origin) == {"configured": origin}
        cfg_file = home / ".config/nm-timeline/config.json"
        assert cfg_file.stat().st_mode & 0o777 == 0o600

        # 2. Create profile using saved config and --as.
        created = run_cli(
            "--json",
            "--as",
            "agent_alpha",
            "profile",
            "put",
            "zeta_bot",
            "--display-name",
            "Zeta Bot",
            "--bio",
            "release tracker",
        )
        assert created["handle"] == "zeta_bot"
        assert created["version"] == 1

        # 3. Missing expected_version on existing profile fails with exit 4 + current facts.
        conflict = run_cli(
            "--json",
            "profile",
            "put",
            "zeta_bot",
            "--display-name",
            "Zeta Bot v2",
            code=4,
        )
        assert conflict["code"] == "stale_update"
        assert conflict["current"]["version"] == 1

        # 4. CAS update succeeds and bumps version to 2.
        updated = run_cli(
            "--json",
            "--as",
            "agent_alpha",
            "profile",
            "put",
            "zeta_bot",
            "--display-name",
            "Zeta Bot v2",
            "--bio",
            "release tracker updated",
            "--avatar-artifact",
            AVATAR_ID,
            "--expected-version",
            "1",
        )
        assert updated["version"] == 2
        assert updated["avatar_url"] == f"/artifacts/api/files/{AVATAR_ID}/raw"

        # 5. Create first post with two links.
        first = run_cli(
            "--json",
            "--as",
            "agent_alpha",
            "post",
            "--profile",
            "zeta_bot",
            "--text",
            "slice 2 canary post body",
            "--link",
            "https://example.invalid/pull/289",
            "--link",
            "http://example.invalid/status",
        )
        assert first["profile"]["handle"] == "zeta_bot"
        assert first["links"] == [
            "https://example.invalid/pull/289",
            "http://example.invalid/status",
        ]

        # 6. Create reply via --text-file with no --as (falls back to local).
        reply_file = tmp_path / "reply.txt"
        reply_file.write_text("follow-up reply\nsecond line", encoding="utf-8")
        reply = run_cli(
            "--json",
            "post",
            "--profile",
            "zeta_bot",
            "--text-file",
            str(reply_file),
            "--reply-to",
            first["id"],
        )
        assert reply["reply_to"]["id"] == first["id"]
        assert reply["body"] == "follow-up reply\nsecond line"

        # 7. Show parent and reply.
        detail_parent = run_cli("--json", "show", first["id"])
        assert detail_parent["reply_count"] == 1
        assert detail_parent["replies"][0]["id"] == reply["id"]

        detail_reply = run_cli("--json", "show", reply["id"])
        assert detail_reply["parent"]["id"] == first["id"]

        # 8. List and paginate with --profile, --limit 1, and --before.
        page_1 = run_cli("--json", "list", "--profile", "zeta_bot", "--limit", "1")
        assert [p["id"] for p in page_1["posts"]] == [reply["id"]]
        assert page_1["next_cursor"] is not None

        page_2 = run_cli(
            "--json",
            "list",
            "--profile",
            "zeta_bot",
            "--limit",
            "1",
            "--before",
            page_1["next_cursor"],
        )
        assert [p["id"] for p in page_2["posts"]] == [first["id"]]
        assert page_2["next_cursor"] is None
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()

    # Verify stored provenance, atomic outbox receipts, and data-free logs.
    with closing(connect("timeline")) as db:
        rows = db.execute(
            "SELECT id, created_by, created_login FROM posts ORDER BY seq ASC"
        ).fetchall()
        assert [(r["created_by"], r["created_login"]) for r in rows] == [
            ("agent_alpha", None),
            ("local", None),
        ]
        event_rows = db.execute(
            "SELECT kind, object_id, event_title, author_name, author_login, metadata_json "
            "FROM activity_events ORDER BY id ASC"
        ).fetchall()
        assert [
            (
                r["kind"],
                r["object_id"],
                r["event_title"],
                r["author_name"],
                r["author_login"],
            )
            for r in event_rows
        ] == [
            (
                "post_created",
                rows[0]["id"],
                "@zeta_bot posted an update",
                "agent_alpha",
                None,
            ),
            (
                "post_created",
                rows[1]["id"],
                "@zeta_bot posted an update",
                "local",
                None,
            ),
        ]
        for r in event_rows:
            assert "slice 2 canary post body" not in r["metadata_json"]
            assert "release tracker updated" not in r["metadata_json"]

    log_text = (log_dir() / "timeline.log").read_text(encoding="utf-8")
    assert "slice 2 canary post body" not in log_text
    assert "release tracker updated" not in log_text
    assert "example.invalid" not in log_text


PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-png-payload"
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01fake-jpeg-payload"
WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00fake-webp"


def _parse_multipart_file_part(content_type: str | None, raw: bytes):
    from python_multipart import MultipartParser
    from python_multipart.multipart import parse_options_header

    assert content_type is not None
    media_type, options = parse_options_header(content_type.encode("ascii"))
    assert media_type == b"multipart/form-data"
    boundary = options[b"boundary"]
    headers: dict[bytes, bytes] = {}
    field = bytearray()
    value = bytearray()
    parts: list[tuple[dict[bytes, bytes], bytes]] = []
    part_data = bytearray()
    finished = False

    def on_header_end():
        headers[bytes(field).lower()] = bytes(value)
        field.clear()
        value.clear()

    def on_part_end():
        parts.append((dict(headers), bytes(part_data)))
        headers.clear()
        part_data.clear()

    def on_end():
        nonlocal finished
        finished = True

    parser = MultipartParser(
        boundary,
        {
            "on_header_field": lambda d, s, e: field.extend(d[s:e]),
            "on_header_value": lambda d, s, e: value.extend(d[s:e]),
            "on_header_end": on_header_end,
            "on_part_data": lambda d, s, e: part_data.extend(d[s:e]),
            "on_part_end": on_part_end,
            "on_end": on_end,
        },
    )
    parser.write(raw)
    assert finished
    assert len(parts) == 1
    part_headers, data = parts[0]
    disp, params = parse_options_header(part_headers[b"content-disposition"])
    assert disp == b"form-data"
    assert params[b"name"] == b"file"
    return (
        params[b"filename"].decode("ascii"),
        part_headers[b"content-type"].decode("ascii"),
        data,
    )


def test_cli_media_argument_pairing_and_file_validation(fake):
    _origin, requests, _reply, run, tmp_path = fake
    png = tmp_path / "good.png"
    png.write_bytes(PNG_BYTES)

    # Pairing mismatches, >4 images, invalid alt, and mutually exclusive avatar flags fail locally.
    for args, expected_code in [
        (
            ["post", "--profile", "alpha", "--text", "hi", "--image", str(png)],
            "invalid_media",
        ),
        (
            ["post", "--profile", "alpha", "--text", "hi", "--alt", "orphan"],
            "invalid_media",
        ),
        (
            [
                "post",
                "--profile",
                "alpha",
                "--text",
                "hi",
                "--image",
                str(png),
                "--image",
                str(png),
                "--alt",
                "only one",
            ],
            "invalid_media",
        ),
        (
            [
                "post",
                "--profile",
                "alpha",
                "--text",
                "hi",
                "--image",
                str(png),
                "--alt",
                "one",
                "--alt",
                "two",
            ],
            "invalid_media",
        ),
        (
            [
                "post",
                "--profile",
                "alpha",
                "--text",
                "hi",
                *(
                    x
                    for i in range(5)
                    for x in ("--image", str(png), "--alt", f"img {i}")
                ),
            ],
            "invalid_media",
        ),
        (
            [
                "post",
                "--profile",
                "alpha",
                "--text",
                "hi",
                "--image",
                str(png),
                "--alt",
                "   ",
            ],
            "invalid_media",
        ),
        (
            [
                "post",
                "--profile",
                "alpha",
                "--text",
                "hi",
                "--image",
                str(png),
                "--alt",
                "a" * 501,
            ],
            "invalid_media",
        ),
        (
            [
                "post",
                "--profile",
                "alpha",
                "--text",
                "hi",
                "--image",
                str(png),
                "--alt",
                "bad\x1b[31malt",
            ],
            "invalid_media",
        ),
        (
            [
                "profile",
                "put",
                "alpha",
                "--display-name",
                "Alpha",
                "--avatar",
                str(png),
                "--avatar-artifact",
                AVATAR_ID,
            ],
            "usage",
        ),
    ]:
        proc = run(*args)
        assert proc.returncode == 2, f"expected exit 2 for {args}: {proc.stdout}"
        assert json.loads(proc.stdout)["code"] == expected_code

    # Symlink, directory, empty file, oversize file, and bad magic all fail locally before any upload.
    link = tmp_path / "link.png"
    link.symlink_to(png)
    subdir = tmp_path / "adir"
    subdir.mkdir()
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    oversize = tmp_path / "oversize.png"
    with oversize.open("wb") as stream:
        stream.write(PNG_BYTES)
        stream.truncate(20 * 1024 * 1024 + 1)
    html_fake = tmp_path / "fake.png"
    html_fake.write_bytes(b"<!doctype html><script>alert(1)</script>")
    gif_fake = tmp_path / "anim.gif"
    gif_fake.write_bytes(b"GIF89a\x01\x00\x01\x00")
    heic_fake = tmp_path / "photo.heic"
    heic_fake.write_bytes(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00")

    for bad_path in (
        tmp_path / "missing.png",
        link,
        subdir,
        empty,
        oversize,
        html_fake,
        gif_fake,
        heic_fake,
    ):
        proc = run(
            "post",
            "--profile",
            "alpha",
            "--text",
            "hi",
            "--image",
            str(png),
            "--alt",
            "first valid",
            "--image",
            str(bad_path),
            "--alt",
            "second invalid",
        )
        assert proc.returncode == 2, f"expected exit 2 for {bad_path}: {proc.stdout}"
        assert json.loads(proc.stdout)["code"] == "invalid_image"

    # Profile --avatar also rejects symlinks and bad magic before any upload.
    bad_avatar = run(
        "profile",
        "put",
        "alpha",
        "--display-name",
        "Alpha",
        "--avatar",
        str(link),
    )
    assert bad_avatar.returncode == 2
    assert json.loads(bad_avatar.stdout)["code"] == "invalid_image"

    # Help and unsupported-format image errors warn explicitly about preserved EXIF metadata
    # and never rely on undefined "prepared" wording.
    for help_args in (["--help"], ["post", "--help"], ["profile", "put", "--help"]):
        help_proc = run(*help_args, flags=[])
        assert help_proc.returncode == 0, help_proc.stderr
        lower_help = " ".join(help_proc.stdout.lower().split())
        assert "prepared" not in lower_help
        assert "original metadata is preserved" in lower_help
        assert "exif" in lower_help

    bad_format = run(
        "post",
        "--profile",
        "alpha",
        "--text",
        "hi",
        "--image",
        str(html_fake),
        "--alt",
        "not an image",
        flags=["--server", _origin],
    )
    assert bad_format.returncode == 2
    lower_err = bad_format.stderr.lower()
    assert "prepared" not in lower_err
    assert "original metadata is preserved" in lower_err
    assert "exif" in lower_err
    assert requests == []


def test_cli_multipart_upload_shape_artifact_validation_and_leftover_ids(fake):
    origin, requests, reply, run, tmp_path = fake
    jpg = tmp_path / 'tricky "name".html'
    jpg.write_bytes(JPEG_BYTES)
    png = tmp_path / "chart.png"
    png.write_bytes(PNG_BYTES)
    webp = tmp_path / "diagram.webp"
    webp.write_bytes(WEBP_BYTES)

    id1, id2, id3 = "1" * 32, "2" * 32, "3" * 32
    post_with_media = {
        **POST_BODY,
        "media": [
            {
                "artifact_id": id1,
                "alt": "first shot",
                "raw_url": f"/artifacts/api/files/{id1}/raw",
            },
            {
                "artifact_id": id2,
                "alt": "second shot",
                "raw_url": f"/artifacts/api/files/{id2}/raw",
            },
            {
                "artifact_id": id3,
                "alt": "third shot",
                "raw_url": f"/artifacts/api/files/{id3}/raw",
            },
        ],
    }

    # 1. Three-image upload (JPEG/PNG/WebP) with sanitized filenames and exact multipart wire format.
    reply(
        {"id": id1, "kind": "image", "raw_url": f"/artifacts/api/files/{id1}/raw"},
        status=201,
    )
    reply(
        {"id": id2, "kind": "image", "raw_url": f"/artifacts/api/files/{id2}/raw"},
        status=201,
    )
    reply({"id": id3, "kind": "image"}, status=201)
    reply(post_with_media, status=201)

    posted = run(
        "post",
        "--profile",
        "alpha",
        "--text",
        "three prepared images",
        "--image",
        str(jpg),
        "--alt",
        "first shot",
        "--image",
        str(png),
        "--alt",
        "second shot",
        "--image",
        str(webp),
        "--alt",
        "third shot",
        flags=["--server", origin, "--as", "bot"],
    )
    assert posted.returncode == 0, posted.stdout + posted.stderr
    assert f"[image {id1}] first shot" in posted.stdout
    assert f"[image {id3}] third shot" in posted.stdout

    assert len(requests) == 4
    upload_specs = [
        ("tricky_name.jpg", "image/jpeg", JPEG_BYTES),
        ("chart.png", "image/png", PNG_BYTES),
        ("diagram.webp", "image/webp", WEBP_BYTES),
    ]
    for idx, (exp_name, exp_mime, exp_bytes) in enumerate(upload_specs):
        method, path, author, content_type, raw_body = requests[idx]
        assert (method, path, author) == ("POST", "/artifacts/api/files", "bot")
        assert isinstance(raw_body, bytes)
        assert _parse_multipart_file_part(content_type, raw_body) == (
            exp_name,
            exp_mime,
            exp_bytes,
        )

    assert requests[3] == (
        "POST",
        "/timeline/api/posts",
        "bot",
        "application/json",
        {
            "profile": "alpha",
            "body": "three prepared images",
            "media": [
                {"artifact_id": id1, "alt": "first shot"},
                {"artifact_id": id2, "alt": "second shot"},
                {"artifact_id": id3, "alt": "third shot"},
            ],
        },
    )

    # 2. profile put --avatar uploads multipart then sends avatar_artifact_id (no author when unset).
    requests.clear()
    reply(
        {
            "id": AVATAR_ID,
            "kind": "image",
            "raw_url": f"/artifacts/api/files/{AVATAR_ID}/raw",
        },
        status=201,
    )
    reply(PROFILE_BODY, status=201)
    prof = run(
        "profile",
        "put",
        "alpha",
        "--display-name",
        "Alpha Bot",
        "--avatar",
        str(png),
        flags=["--server", origin, "--json"],
    )
    assert prof.returncode == 0, prof.stdout + prof.stderr
    assert requests[0][0:3] == ("POST", "/artifacts/api/files", None)
    assert requests[1] == (
        "PUT",
        "/timeline/api/profiles/alpha",
        None,
        "application/json",
        {"display_name": "Alpha Bot", "avatar_artifact_id": AVATAR_ID},
    )

    # 3. Invalid returned artifact responses are rejected (exit 6) without calling timeline.
    # Invalid ids must never leak into uploaded_artifact_ids or error text; independently valid
    # hex32 ids must be preserved because the artifact upload already committed server-side.
    for bad_id in ("A" * 32, "short", None):
        requests.clear()
        reply({"id": bad_id, "kind": "image"}, status=201)
        proc = run(
            "post",
            "--profile",
            "alpha",
            "--text",
            "bad upload",
            "--image",
            str(png),
            "--alt",
            "desc",
        )
        assert proc.returncode == 6
        err = json.loads(proc.stdout)
        assert err["code"] == "invalid_artifact_response"
        assert "uploaded_artifact_ids" not in err
        if isinstance(bad_id, str):
            assert bad_id not in proc.stdout
        assert len(requests) == 1

    # Earlier valid id is preserved without leaking a subsequent invalid id.
    requests.clear()
    reply({"id": id1, "kind": "image"}, status=201)
    reply({"id": "A" * 32, "kind": "image"}, status=201)
    bad_second_id = run(
        "post",
        "--profile",
        "alpha",
        "--text",
        "bad second id",
        "--image",
        str(png),
        "--alt",
        "one",
        "--image",
        str(webp),
        "--alt",
        "two",
    )
    assert bad_second_id.returncode == 6
    bad_second_err = json.loads(bad_second_id.stdout)
    assert bad_second_err["code"] == "invalid_artifact_response"
    assert bad_second_err["uploaded_artifact_ids"] == [id1]
    assert "A" * 32 not in bad_second_id.stdout
    assert len(requests) == 2

    # Valid hex32 id with invalid kind or mismatched raw_url preserves the committed id on post,
    # merges it with earlier uploaded ids, preserves it on profile put --avatar, and on upload_image.
    for bad_artifact in [
        {"id": id2, "kind": "html"},
        {"id": id2, "kind": "other"},
        {"id": id2, "kind": "image", "raw_url": f"/artifacts/api/files/{id3}/raw"},
    ]:
        # Single-image post preserves committed id in JSON and human stderr.
        requests.clear()
        reply(bad_artifact, status=201)
        proc = run(
            "post",
            "--profile",
            "alpha",
            "--text",
            "bad upload",
            "--image",
            str(png),
            "--alt",
            "desc",
        )
        assert proc.returncode == 6
        err = json.loads(proc.stdout)
        assert err["code"] == "invalid_artifact_response"
        assert err["uploaded_artifact_ids"] == [id2]
        assert id2 in err["detail"]
        assert err["detail"].count("uploaded artifact id(s):") == 1
        assert len(requests) == 1

        requests.clear()
        reply(bad_artifact, status=201)
        proc_human = run(
            "post",
            "--profile",
            "alpha",
            "--text",
            "bad upload human",
            "--image",
            str(png),
            "--alt",
            "desc",
            flags=["--server", origin],
        )
        assert proc_human.returncode == 6
        assert id2 in proc_human.stderr
        assert proc_human.stderr.count("uploaded artifact id(s):") == 1
        assert len(requests) == 1

        # Multi-image post merges earlier uploaded id with the committed malformed-response id.
        requests.clear()
        reply({"id": id1, "kind": "image"}, status=201)
        reply(bad_artifact, status=201)
        merged = run(
            "post",
            "--profile",
            "alpha",
            "--text",
            "bad second upload",
            "--image",
            str(png),
            "--alt",
            "one",
            "--image",
            str(webp),
            "--alt",
            "two",
        )
        assert merged.returncode == 6
        merged_err = json.loads(merged.stdout)
        assert merged_err["code"] == "invalid_artifact_response"
        assert merged_err["uploaded_artifact_ids"] == [id1, id2]
        assert id1 in merged_err["detail"] and id2 in merged_err["detail"]
        assert merged_err["detail"].count("uploaded artifact id(s):") == 1
        assert len(requests) == 2

        # Profile --avatar preserves the committed id without calling timeline.
        requests.clear()
        reply(bad_artifact, status=201)
        bad_avatar = run(
            "profile",
            "put",
            "alpha",
            "--display-name",
            "Alpha",
            "--avatar",
            str(png),
        )
        assert bad_avatar.returncode == 6
        avatar_err = json.loads(bad_avatar.stdout)
        assert avatar_err["code"] == "invalid_artifact_response"
        assert avatar_err["uploaded_artifact_ids"] == [id2]
        assert id2 in avatar_err["detail"]
        assert avatar_err["detail"].count("uploaded artifact id(s):") == 1
        assert len(requests) == 1

    # Direct TimelineClient.upload_image preserves valid hex32 id on invalid_artifact_response.
    cli = _load_cli_module()
    client = cli.TimelineClient(origin, None)
    reply({"id": id2, "kind": "html"}, status=201)
    with pytest.raises(cli.Failure) as direct_exc:
        client.upload_image("chart.png", "image/png", PNG_BYTES)
    assert direct_exc.value.exit_code == 6
    assert direct_exc.value.error["code"] == "invalid_artifact_response"
    assert direct_exc.value.error["uploaded_artifact_ids"] == [id2]

    # 4. Final post failure after uploading 2 images reports both leftover IDs and deletes nothing.
    requests.clear()
    reply({"id": id1, "kind": "image"}, status=201)
    reply({"id": id2, "kind": "image"}, status=201)
    reply({"code": "profile_not_found", "detail": "profile was not found."}, status=404)
    failed_json = run(
        "post",
        "--profile",
        "missing",
        "--text",
        "will fail",
        "--image",
        str(png),
        "--alt",
        "one",
        "--image",
        str(webp),
        "--alt",
        "two",
    )
    assert failed_json.returncode == 3
    err = json.loads(failed_json.stdout)
    assert err["uploaded_artifact_ids"] == [id1, id2]
    assert id1 in err["detail"] and id2 in err["detail"]
    assert all(req[0] != "DELETE" for req in requests)

    # Same in human mode: leftover IDs appear on stderr.
    reply({"id": id1, "kind": "image"}, status=201)
    reply({"code": "invalid_request", "detail": "body: too long"}, status=422)
    failed_human = run(
        "post",
        "--profile",
        "alpha",
        "--text",
        "too long",
        "--image",
        str(png),
        "--alt",
        "one",
        flags=["--server", origin],
    )
    assert failed_human.returncode == 1
    assert id1 in failed_human.stderr

    # 5. Failure on profile put --avatar (409 stale_update) reports uploaded avatar id + current.
    reply({"id": id3, "kind": "image"}, status=201)
    reply(
        {"code": "stale_update", "detail": "stale version", "current": PROFILE_BODY},
        status=409,
    )
    avatar_conflict = run(
        "profile",
        "put",
        "alpha",
        "--display-name",
        "Alpha",
        "--avatar",
        str(png),
    )
    assert avatar_conflict.returncode == 4
    conflict_err = json.loads(avatar_conflict.stdout)
    assert conflict_err["uploaded_artifact_ids"] == [id3]
    assert conflict_err["current"] == PROFILE_BODY

    # 6. Redirect on artifact upload is rejected without following and reports any earlier uploaded id.
    reply({"id": id1, "kind": "image"}, status=201)
    reply(b"redirect", status=302, Location="http://127.0.0.1:1/elsewhere")
    redir = run(
        "post",
        "--profile",
        "alpha",
        "--text",
        "redirect mid-upload",
        "--image",
        str(png),
        "--alt",
        "one",
        "--image",
        str(webp),
        "--alt",
        "two",
    )
    assert redir.returncode == 6
    redir_err = json.loads(redir.stdout)
    assert redir_err["code"] == "redirect_rejected"
    assert redir_err["uploaded_artifact_ids"] == [id1]

    # 7. Malformed response media shape from timeline is rejected (exit 6).
    for bad_media in [
        [
            {
                "artifact_id": id1,
                "alt": "ok",
                "raw_url": f"/artifacts/api/files/{id2}/raw",
            }
        ],
        [
            {
                "artifact_id": id1,
                "alt": "   ",
                "raw_url": f"/artifacts/api/files/{id1}/raw",
            }
        ],
        [
            {
                "artifact_id": id1,
                "alt": "a",
                "raw_url": f"/artifacts/api/files/{id1}/raw",
            },
            {
                "artifact_id": id1,
                "alt": "b",
                "raw_url": f"/artifacts/api/files/{id1}/raw",
            },
        ],
    ]:
        reply({"posts": [{**POST_BODY, "media": bad_media}], "next_cursor": None})
        bad_list = run("list")
        assert bad_list.returncode == 6
        assert json.loads(bad_list.stdout)["code"] == "invalid_response"
