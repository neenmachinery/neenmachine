import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from nm_core.config import log_dir
from nm_core.manifest import LOOPBACK, Manifest
from nm_core.pages import isolation_headers
from nm_platform.cli import REPO, Jobs
from nm_platform.render import caddyfile, service_plist
from nm_platform.scaffold import create, register
from nm_platform.scratch import scratch_gateway


def parse_csp(header: str) -> dict[str, set[str]]:
    directives: dict[str, set[str]] = {}
    for part in header.split(";"):
        tokens = part.strip().split()
        if not tokens:
            continue
        name = tokens[0]
        assert name not in directives, f"duplicate CSP directive: {name}"
        directives[name] = set(tokens[1:])
    return directives


def assert_main_origin_csp(header: str, *, pages_origin: str | None = None) -> None:
    directives = parse_csp(header)
    expected_frames = {"'self'"} | ({pages_origin} if pages_origin else set())
    assert directives.get("default-src") == {"'self'"}
    assert directives.get("script-src") == {"'self'"}
    assert directives.get("style-src") == {"'self'", "'unsafe-inline'"}
    assert directives.get("img-src") == {"'self'", "data:", "blob:"}
    assert directives.get("font-src") == {"'self'", "data:", "blob:"}
    assert directives.get("media-src") == {"'self'", "blob:"}
    assert directives.get("connect-src") == {"'self'"}
    assert directives.get("worker-src") == {"'self'", "blob:"}
    assert directives.get("frame-src") == expected_frames
    assert directives.get("object-src") == {"'none'"}
    assert directives.get("base-uri") == {"'none'"}
    assert directives.get("form-action") == {"'self'"}
    assert directives.get("frame-ancestors") == {"'self'"}


def test_scaffold_generates_formatted_app_and_registered_page(tmp_path):
    directory = tmp_path / "sample-app"
    create(directory, tmp_path, "sample-app", 8103, [])
    assert "fetch('/sample-app/api/hello'" in (tmp_path / "sample-app.tsx").read_text()
    routes = (REPO / "web/src/main.tsx").read_text()
    entry = "{ path: '/sample-app', name: 'sample-app', lazy: () => import('./pages/sample-app') },\n]"
    assert entry in register(routes, "sample-app")
    source = directory / "src/nm_svc_sample_app/app.py"
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "format", "--check", str(source)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def manifest(name: str, route: str, port: int) -> Manifest:
    return Manifest(name, route, port, Path("services") / name)


def test_gateway_proxies_only_service_api_before_web_app(tmp_path):
    config = caddyfile(
        [
            manifest("dashboard", "/", 8100),
            manifest("hello", "/hello", 8101),
            manifest("hellox", "/hellox", 8102),
            manifest("hello-admin", "/hello/admin", 8103),
        ],
        8080,
        tmp_path / "checkout with spaces",
    )
    caddy_log = json.dumps(str(log_dir() / "caddy.log"), ensure_ascii=False)
    prefix = (
        "{\n\tauto_https off\n\tadmin off\n"
        f"\tlog {{\n\t\toutput file {caddy_log} {{\n"
        "\t\t\troll_size 5MiB\n\t\t\troll_keep 3\n\t\t}\n"
        "\t\tformat filter {\n\t\t\twrap json\n"
        "\t\t\trequest>uri delete\n"
        "\t\t\trequest>headers>Tailscale-User-Login delete\n"
        "\t\t\trequest>headers>Tailscale-User-Name delete\n"
        "\t\t\trequest>headers>Tailscale-User-Profile-Pic delete\n\t\t}\n\t}\n}\n\n"
        "http://:8080 {\n\tbind 127.0.0.1\n"
    )
    assert config.startswith(prefix)
    header_line, rest = config.removeprefix(prefix).split("\n", 1)
    assert header_line.startswith("\theader Content-Security-Policy ")
    assert_main_origin_csp(
        json.loads(header_line.removeprefix("\theader Content-Security-Policy "))
    )
    assert rest.startswith(
        "\t@encodable not path /artifacts/api/files/*/raw\n"
        "\tencode @encodable zstd gzip\n\troute {\n"
    )
    routes = [
        "path /hello/admin/api /hello/admin/api/* /hello/admin/healthz",
        "path /hellox/api /hellox/api/* /hellox/healthz",
        "path /hello/api /hello/api/* /hello/healthz",
        "@dashboard path /api /api/* /healthz",
        "handle @dashboard {\n\t\t\treverse_proxy 127.0.0.1:8100",
        f'root * "{tmp_path / "checkout with spaces/web/dist"}"',
        "try_files {path} /index.html",
    ]
    offsets = [config.index(route) for route in routes]
    assert offsets == sorted(offsets)
    for index, port in enumerate((8103, 8102, 8101)):
        assert (
            f"handle @service{index} {{\n\t\t\treverse_proxy 127.0.0.1:{port}" in config
        )
    for directive in (
        "0.0.0.0",
        "handle_path",
        "strip_prefix",
        "header_up",
        "/hello/*",
    ):
        assert directive not in config


def test_gateway_without_dashboard_returns_not_found(tmp_path):
    config = caddyfile([], 8180, tmp_path)
    assert "http://:8180 {" in config
    assert 'respond "Not found" 404' in config
    assert "reverse_proxy" not in config


def test_tests_never_render_the_live_caddy_admin(tmp_path):
    config = caddyfile([manifest("dashboard", "/", 8100)], 8080, tmp_path)
    assert "127.0.0.1:2019" not in config, "tests must not render the live admin"
    assert "\tadmin off\n" in config


def test_caddy_admin_port_defaults_to_the_live_gateway(monkeypatch, tmp_path):
    monkeypatch.delenv("NM_CADDY_ADMIN_PORT")
    assert "\tadmin 127.0.0.1:2019\n" in caddyfile([], 8080, tmp_path)
    monkeypatch.setenv("NM_CADDY_ADMIN_PORT", "8191")
    assert "\tadmin 127.0.0.1:8191\n" in caddyfile([], 8080, tmp_path)
    for value in ("0", "70000", "127.0.0.1:2019", "-1"):
        monkeypatch.setenv("NM_CADDY_ADMIN_PORT", value)
        with pytest.raises(ValueError, match="NM_CADDY_ADMIN_PORT"):
            caddyfile([], 8080, tmp_path)


@pytest.mark.parametrize("pages", ["443", "10000"])
def test_caddy_never_uses_serve_ports_for_pages(tmp_path, monkeypatch, pages):
    monkeypatch.setenv("NM_PAGES_PORT", pages)
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    with pytest.raises(
        ValueError, match="conflicts.*NM_PAGES_PORT|NM_PAGES_PORT conflicts"
    ):
        caddyfile([manifest("artifacts", "/artifacts", 8102)], 8080, tmp_path)


CADDY = shutil.which("caddy")


@pytest.mark.skipif(CADDY is None, reason="caddy is not installed")
def test_gateway_proxies_requests_with_tailnet_host(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    body = b"hello from the upstream"
    # Above Caddy's 512-byte minimum, so the gateway would compress it.
    text = b"compressible text\n" * 200

    denied = {
        "Cookie": "gate=fixture-cookie",
        "Tailscale-User-Login": "fixture-login",
        "Tailscale-User-Name": "fixture-name",
        "Tailscale-User-Profile-Pic": "fixture-picture",
    }
    captured = []
    probe = "/s/" + "X" * 43 + "/"

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            captured.append((self.path, self.headers))
            if self.path == probe + "failed":
                self.close_connection = True
                return
            payload = text if self.path.endswith(("/raw", "/files")) else body
            self.send_response(200)
            if self.path.endswith("/raw"):
                self.send_header("Content-Security-Policy", "sandbox")
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(payload)

    def request(path, headers=None, *, port=None, method="GET"):
        connection = HTTPConnection(LOOPBACK, port or gateway_port, timeout=2)
        try:
            connection.request(
                method,
                path,
                headers={
                    "Host": "example-machine.example-tailnet.ts.net",
                    **(headers or {}),
                },
            )
            response = connection.getresponse()
            if headers:
                return response.status, response.headers
            return response.status, response.read()
        finally:
            connection.close()

    # A dotted checkout path, like the deploy checkout under `.worktrees/`.
    root = tmp_path / ".worktrees"
    shutil.copytree(REPO / "web/kit", root / "web/kit")
    (root / "web/kit/v1/.secret").write_text("not kit")
    (root / "web/kit/v1/.hidden").mkdir()
    (root / "web/kit/v1/.hidden/x.css").write_text("not kit")
    with HTTPServer((LOOPBACK, 0), Upstream) as upstream:
        server = threading.Thread(target=upstream.serve_forever)
        server.start()
        try:
            with scratch_gateway(
                [manifest("artifacts", "/artifacts", upstream.server_port)], root
            ) as gateway:
                gateway_port, pages_port = gateway.port, gateway.pages_port
                status, received = request("/artifacts/api/status")
                assert status == 200
                assert received == body
                assert request("/artifacts/healthz") == (200, body)
                for page in ("/artifacts", "/artifacts/apix", "/artifacts-extra"):
                    assert request(page) == (404, b"Not found"), page
                gzip = {"Accept-Encoding": "gzip"}
                status, headers = request("/artifacts/api/files", gzip)
                assert (status, headers["Content-Encoding"]) == (200, "gzip")
                policies = headers.get_all("Content-Security-Policy")
                assert policies and len(policies) == 1
                assert_main_origin_csp(
                    policies[0], pages_origin="https://pages.test:10000"
                )
                main_policy = policies[0]
                # A full raw download keeps its size and range support.
                status, headers = request("/artifacts/api/files/7/raw", gzip)
                assert status == 200 and "Content-Encoding" not in headers
                assert headers["Content-Length"] == str(len(text))
                assert headers["Accept-Ranges"] == "bytes"
                # The upstream policy is kept next to the gateway's.
                assert sorted(headers.get_all("Content-Security-Policy")) == sorted(
                    [main_policy, "sandbox"]
                )
                status, received = request(probe, denied, port=pages_port)
                assert status == 200
                assert received["Referrer-Policy"] == "no-referrer"
                assert len(received.get_all("Content-Security-Policy")) == 1
                assert "frame-ancestors 'self'" not in str(received)
                path, forwarded = captured[-1]
                assert path == probe and forwarded["X-NM-Pages"] == "1"
                assert not any(key in forwarded for key in denied)

                status, _ = request("/artifacts/api/files", {"X-NM-Pages": "1"})
                assert status == 200 and "X-NM-Pages" not in captured[-1][1]
                count = len(captured)
                for path, method, code in [
                    ("/artifacts/api/files", "GET", 404),
                    (probe, "POST", 405),
                ]:
                    status, headers = request(
                        path, denied, port=pages_port, method=method
                    )
                    assert status == code
                    assert (
                        headers["Content-Security-Policy"]
                        == received["Content-Security-Policy"]
                    )
                    assert headers["Cache-Control"] == "no-cache"
                assert len(captured) == count
                status, headers = request(probe + "failed", denied, port=pages_port)
                assert status == 502
                assert (
                    headers["Content-Security-Policy"]
                    == received["Content-Security-Policy"]
                )
                assert headers["Cache-Control"] == "no-cache"

                # The page kit is served by Caddy alone, with the pages policy.
                policy = received["Content-Security-Policy"]
                count = len(captured)
                for css in ("/_kit/v1/nm-page.css", "/_kit/v2/nm-page.css"):
                    status, headers = request(css, denied, port=pages_port)
                    assert status == 200
                    assert headers.get_all("Content-Security-Policy") == [policy]
                    for key in ("Referrer-Policy", "X-Content-Type-Options"):
                        assert headers[key] == received[key]
                    assert headers["Access-Control-Allow-Origin"] == "null"
                    assert headers["Cache-Control"] == "no-cache"
                    etag = headers["ETag"]
                    assert etag
                    status, _ = request(css, {"If-None-Match": etag}, port=pages_port)
                    assert status == 304
                font = "/_kit/v2/fonts/IoskeleyMono-Regular.woff2"
                status, headers = request(font, denied, port=pages_port)
                assert (status, headers["Content-Type"]) == (200, "font/woff2")
                assert headers["Access-Control-Allow-Origin"] == "null"
                font = "/_kit/v1/katex-0.19.1/fonts/KaTeX_Main-Regular.woff2"
                status, headers = request(font, denied, port=pages_port)
                assert (status, headers["Content-Type"]) == (200, "font/woff2")
                assert headers["Cache-Control"] == "public, max-age=31536000, immutable"
                assert headers["Access-Control-Allow-Origin"] == "null"
                status, headers = request(css, denied, port=pages_port, method="POST")
                assert (status, headers["Allow"]) == (405, "GET, HEAD")
                for path in (
                    "/_kit",
                    "/_kit/",
                    "/_kit/v1",
                    "/_kit/v1/",
                    "/_kit/v1/katex-0.19.1/",
                    "/_kit/v1/missing.css",
                    "/_kit/v1/katex-0.19.1/missing.css",
                    "/_kit/v1/../../AGENTS.md",
                    "/_kit/v1/%2e%2e/%2e%2e/AGENTS.md",
                    "/_kit/v1/%2E%2E%2F%2E%2E%2FAGENTS.md",
                    "/_kit/../web/kit/v1/nm-page.css",
                    "/_kit/%2e%2e/web/kit/v1/nm-page.css",
                    "/_kit/v1/.secret",
                    "/_kit/v1/%2esecret",
                    "/_kit/v1/.hidden/x.css",
                ):
                    status, headers = request(path, denied, port=pages_port)
                    assert status == 404, path
                    assert headers.get_all("Content-Security-Policy") == [policy]
                    assert headers["Cache-Control"] == "no-cache", path
                assert len(captured) == count, "a kit request reached artifacts"
        finally:
            upstream.shutdown()
            server.join()


def test_service_agent_uses_repo_python_and_loopback(tmp_path):
    repo, logs = tmp_path / "repo", tmp_path / "logs"
    service = manifest("hello-admin", "/artifacts/admin", 8103)
    data = tmp_path / "data"
    exported = {
        "PATH": "/example/bin:/usr/bin",
        "NM_TZ": "UTC",
        "NM_EXAMPLE_SETTING": "enabled",
        "NM_HOME": "~/repo",
        "NM_LOG_DIR": "~/logs",
        "NM_DATA_DIR": "~/data",
        "SECRET_X": "not-for-launchd",
    }
    job = plistlib.loads(service_plist(service, repo, logs, data, repo, exported))
    assert job["EnvironmentVariables"] == {
        "PATH": exported["PATH"],
        "NM_TZ": "UTC",
        "NM_EXAMPLE_SETTING": "enabled",
        "NM_HOME": str(repo),
        "NM_LOG_DIR": str(logs),
        "NM_DATA_DIR": str(data),
    }
    assert job["Label"] == "dev.neenmachine.hello-admin"
    assert job["ProgramArguments"] == [
        str(repo / ".venv/bin/python"),
        "-m",
        "uvicorn",
        "nm_svc_hello_admin.app:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8103",
        "--no-access-log",
        "--timeout-graceful-shutdown",
        "3",
    ]
    assert job["WorkingDirectory"] == str(repo)
    assert job["RunAtLoad"] is True
    assert job["KeepAlive"] is True
    assert job["ThrottleInterval"] > 0
    assert job["StandardOutPath"] == str(logs / "hello-admin.out.log")
    assert job["StandardErrorPath"] == str(logs / "hello-admin.err.log")


def test_service_agent_gets_fixed_path_with_gh_not_exported_path(tmp_path):
    # NM-300: without PATH launchd's default lacks Homebrew, so the agent's
    # GET-only `gh` reads failed with cli_missing.
    repo, logs, data = tmp_path / "repo", tmp_path / "logs", tmp_path / "data"
    exported = {"PATH": "/operator/bin:/opt/homebrew/bin:/usr/bin", "NM_TZ": "UTC"}
    job = plistlib.loads(
        service_plist(
            manifest("agent", "/agent", 8105), repo, logs, data, repo, exported
        )
    )
    path = job["EnvironmentVariables"].get("PATH", "")
    assert "/opt/homebrew/bin" in path.split(":"), "agent plist PATH lacks gh"
    assert path != exported["PATH"]
    assert "/operator/bin" not in path.split(":")
    assert all(Path(entry).is_absolute() for entry in path.split(":"))


def test_jobs_up_restarts_unchanged_running_service(tmp_path, monkeypatch):
    calls = []

    def record(*args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(Jobs, "call", staticmethod(record))
    jobs = Jobs(tmp_path)
    calls.clear()  # Ignore the constructor's GUI domain check.
    label = "dev.neenmachine.example"
    path = tmp_path / f"{label}.plist"
    content = plistlib.dumps({"Label": label})
    path.write_bytes(content)

    jobs.up("example", path, "running", content)

    assert calls == [("kickstart", "-k", f"gui/{os.getuid()}/{label}")]


def test_caddyfile_redacts_request_uri_and_preserves_method_host_and_identity_filters(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    expected_filter = (
        "\t\tformat filter {\n"
        "\t\t\twrap json\n"
        "\t\t\trequest>uri delete\n"
        "\t\t\trequest>headers>Tailscale-User-Login delete\n"
        "\t\t\trequest>headers>Tailscale-User-Name delete\n"
        "\t\t\trequest>headers>Tailscale-User-Profile-Pic delete\n"
        "\t\t}\n"
    )
    configs = [
        caddyfile([manifest("documents", "/documents", 8104)], 8080, tmp_path),
        caddyfile([manifest("hello", "/hello", 8101)], 8080, tmp_path),
        caddyfile([manifest("artifacts", "/artifacts", 8102)], 8080, tmp_path),
    ]
    for config in configs:
        assert expected_filter in config
        assert "request>method" not in config
        assert "request>host" not in config
    assert "\t\texclude http.log.error.pages\n" in configs[2]

    if CADDY is not None:
        result = subprocess.run(
            [CADDY, "adapt", "--config", "-", "--adapter", "caddyfile"],
            input=configs[0],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        adapted = json.loads(result.stdout)
        encoder = adapted["logging"]["logs"]["default"]["encoder"]
        assert encoder == {
            "format": "filter",
            "wrap": {"format": "json"},
            "fields": {
                "request>uri": {"filter": "delete"},
                "request>headers>Tailscale-User-Login": {"filter": "delete"},
                "request>headers>Tailscale-User-Name": {"filter": "delete"},
                "request>headers>Tailscale-User-Profile-Pic": {"filter": "delete"},
            },
        }


@pytest.mark.skipif(CADDY is None, reason="caddy is not installed")
def test_caddy_log_omits_tailnet_identity_on_upstream_errors(tmp_path):
    identity = {
        "Tailscale-User-Login": "fixture-login@example.test",
        "Tailscale-User-Name": "Fixture Name",
        "Tailscale-User-Profile-Pic": "https://example.test/fixture-picture.png",
    }
    with socket.socket() as sock:  # a closed loopback port: a dead upstream
        sock.bind((LOOPBACK, 0))
        dead = sock.getsockname()[1]
    with scratch_gateway([manifest("hello", "/hello", dead)], tmp_path) as gateway:
        connection = HTTPConnection(LOOPBACK, gateway.port, timeout=2)
        try:
            connection.request(
                "GET",
                "/hello/api/status?token=secret-token-value",
                headers={"Host": "gateway.example.test", **identity},
            )
            assert connection.getresponse().status == 502
        finally:
            connection.close()
        deadline = time.monotonic() + 5
        while '"status":502' not in (
            text := gateway.log.read_text() if gateway.log.exists() else ""
        ):
            assert time.monotonic() < deadline, text
            time.sleep(0.05)
    entries = [json.loads(line) for line in text.splitlines() if '"status":502' in line]
    assert entries, text
    req = entries[-1]["request"]
    assert req["method"] == "GET"
    assert req["host"] == "gateway.example.test"
    assert "uri" not in req
    assert "/hello/api/status" not in text
    assert "secret-token-value" not in text
    leaked = [value for value in identity.values() if value in text]
    assert not leaked, text


@pytest.mark.skipif(CADDY is None, reason="caddy is not installed")
def test_caddy_error_log_omits_request_uri_query_and_preserves_method_host(tmp_path):
    canary = "imsg-private-external-id-canary-9981"
    identity = {
        "Tailscale-User-Login": "fixture-login@example.test",
        "Tailscale-User-Name": "Fixture Name",
        "Tailscale-User-Profile-Pic": "https://example.test/fixture-picture.png",
    }
    with socket.socket() as sock:  # a closed loopback port: a dead upstream
        sock.bind((LOOPBACK, 0))
        dead = sock.getsockname()[1]
    with scratch_gateway(
        [manifest("documents", "/documents", dead)], tmp_path
    ) as gateway:
        connection = HTTPConnection(LOOPBACK, gateway.port, timeout=2)
        try:
            connection.request(
                "POST",
                f"/documents/api/documents?source=imessage&external_id={canary}",
                headers={"Host": "vault.example.test", **identity},
            )
            assert connection.getresponse().status == 502
        finally:
            connection.close()
        deadline = time.monotonic() + 5
        while '"status":502' not in (
            text := gateway.log.read_text() if gateway.log.exists() else ""
        ):
            assert time.monotonic() < deadline, text
            time.sleep(0.05)
    entries = [json.loads(line) for line in text.splitlines() if '"status":502' in line]
    assert entries, text
    req = entries[-1]["request"]
    assert req["method"] == "POST"
    assert req["host"] == "vault.example.test"
    assert "uri" not in req
    assert canary not in text
    assert "external_id" not in text
    assert "/documents/api/documents" not in text
    for header_name in (
        "Tailscale-User-Login",
        "Tailscale-User-Name",
        "Tailscale-User-Profile-Pic",
    ):
        assert header_name not in req.get("headers", {})
    leaked = [value for value in identity.values() if value in text]
    assert not leaked, text
    stderr_text = (tmp_path / "caddy.err.log").read_text()
    assert canary not in stderr_text
    assert not any(value in stderr_text for value in identity.values()), stderr_text


@pytest.mark.skipif(CADDY is None, reason="caddy is not installed")
def test_gateway_sets_main_origin_csp_and_keeps_pages_and_kit_isolated(
    tmp_path, monkeypatch
):
    pages_origin = "https://pages.test:10000"
    app_origin = "https://pages.test"
    monkeypatch.setenv("NM_PAGES_ORIGIN", pages_origin)
    seen: list[tuple[str, str | None]] = []

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Tailscale-User-Login")))
            payload = b"ok"
            self.send_response(200)
            if self.path.endswith("/raw"):
                self.send_header("Content-Security-Policy", "sandbox")
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            return

    def get(path: str, *, port: int, headers: dict[str, str] | None = None):
        connection = HTTPConnection(LOOPBACK, port, timeout=2)
        try:
            connection.request(
                "GET",
                path,
                headers={"Host": "pages.test", **(headers or {})},
            )
            response = connection.getresponse()
            body = response.read()
            return response.status, response.headers, body
        finally:
            connection.close()

    root = tmp_path / "app"
    (root / "web/dist/assets").mkdir(parents=True)
    (root / "web/dist/index.html").write_text("<!doctype html><div id='root'></div>")
    (root / "web/dist/assets/entry.js").write_text("console.log('ok');")
    for suffix in ("zst", "br"):
        (root / f"web/dist/assets/entry.js.{suffix}").write_text(f"{suffix} sidecar")
    shutil.copytree(REPO / "web/kit", root / "web/kit")

    with (
        HTTPServer((LOOPBACK, 0), Upstream) as dashboard_upstream,
        HTTPServer((LOOPBACK, 0), Upstream) as artifacts_upstream,
    ):
        threads = [
            threading.Thread(target=server.serve_forever)
            for server in (dashboard_upstream, artifacts_upstream)
        ]
        for thread in threads:
            thread.start()
        try:
            manifests = [
                manifest("dashboard", "/", dashboard_upstream.server_port),
                manifest("artifacts", "/artifacts", artifacts_upstream.server_port),
            ]
            with scratch_gateway(manifests, root) as gateway:
                for path in ("/", "/tasks", "/activity/42", "/assets/entry.js"):
                    status, headers, _ = get(path, port=gateway.port)
                    assert status == 200, path
                    policies = headers.get_all("Content-Security-Policy")
                    assert policies and len(policies) == 1, (path, policies)
                    assert_main_origin_csp(policies[0], pages_origin=pages_origin)

                # Assets come from the build's precompressed sidecars, with the asset cache.
                for accept, encoding in (("zstd, br, gzip", "zst"), ("gzip, br", "br")):
                    status, headers, body = get(
                        "/assets/entry.js",
                        port=gateway.port,
                        headers={"Accept-Encoding": accept},
                    )
                    assert status == 200
                    assert body == f"{encoding} sidecar".encode()
                    assert headers["Cache-Control"] == (
                        "public, max-age=31536000, immutable"
                    )

                # Main-origin API preserves Tailscale identity headers and adds CSP.
                identity = {"Tailscale-User-Login": "alice@example.test"}
                status, headers, _ = get(
                    "/api/services", port=gateway.port, headers=identity
                )
                assert status == 200
                assert seen[-1] == ("/api/services", "alice@example.test")
                assert_main_origin_csp(
                    headers["Content-Security-Policy"], pages_origin=pages_origin
                )

                # Raw artifact keeps its upstream `sandbox` alongside main-origin CSP.
                status, headers, _ = get(
                    "/artifacts/api/files/7/raw", port=gateway.port
                )
                assert status == 200
                policies = headers.get_all("Content-Security-Policy")
                assert policies and len(policies) == 2 and "sandbox" in policies
                main_policy = next(policy for policy in policies if policy != "sandbox")
                assert_main_origin_csp(main_policy, pages_origin=pages_origin)

                # Separate pages listener and `/_kit/v2/` keep only pages isolation CSP.
                expected_pages_csp = isolation_headers(pages_origin, app_origin)[
                    "Content-Security-Policy"
                ]
                status, headers, _ = get(
                    "/p/demo/", port=gateway.pages_port, headers=identity
                )
                assert status == 200
                assert seen[-1] == ("/p/demo/", None)
                assert headers.get_all("Content-Security-Policy") == [
                    expected_pages_csp
                ]
                assert (
                    "frame-ancestors 'self'" not in headers["Content-Security-Policy"]
                )

                for kit_path in (
                    "/_kit/v2/nm-page.css",
                    "/_kit/v2/fonts/IoskeleyMono-Regular.woff2",
                ):
                    status, headers, _ = get(kit_path, port=gateway.pages_port)
                    assert status == 200, kit_path
                    assert headers.get_all("Content-Security-Policy") == [
                        expected_pages_csp
                    ]
                    assert headers["Access-Control-Allow-Origin"] == "null"
        finally:
            for server in (dashboard_upstream, artifacts_upstream):
                server.shutdown()
            for thread in threads:
                thread.join()


def test_gateway_marks_mcp_requests_and_overwrites_a_client_marker(tmp_path):
    # The mcp service refuses loopback-only keys on requests with this marker.
    seen = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            seen.append(self.headers.get_all("X-NM-Gateway"))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with HTTPServer((LOOPBACK, 0), Upstream) as upstream:
        server = threading.Thread(target=upstream.serve_forever)
        server.start()
        try:
            with scratch_gateway(
                [manifest("mcp", "/mcp", upstream.server_port)], tmp_path
            ) as gateway:
                for headers in ({}, {"X-NM-Gateway": "0"}):
                    connection = HTTPConnection(LOOPBACK, gateway.port, timeout=2)
                    try:
                        connection.request("GET", "/mcp/api/mcp", headers=headers)
                        assert connection.getresponse().status == 200
                    finally:
                        connection.close()
        finally:
            upstream.shutdown()
            server.join()
    assert seen == [["1"], ["1"]]
