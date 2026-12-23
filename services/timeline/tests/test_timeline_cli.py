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
    requests: list[tuple[str, str, str | None, str | None, dict | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            parsed = json.loads(raw) if raw else None
            requests.append(
                (
                    self.command,
                    self.path,
                    self.headers.get("X-Neenmachine-Author"),
                    self.headers.get("Content-Type"),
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
