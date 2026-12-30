"""Render launchd jobs and the single local Caddy gateway."""

import json
import os
import plistlib
from collections.abc import Mapping
from pathlib import Path

from nm_core import agent
from nm_core.config import log_dir
from nm_core.manifest import LOOPBACK, Manifest
from nm_core.pages import PAGES_DISPATCH, isolation_headers, pages_origins

from .ports import listener_ports


def main_csp(pages_origin: str | None = None) -> str:
    """Content-Security-Policy for the main Caddy app origin."""
    frame_src = (
        f"frame-src 'self' {pages_origin}"
        if pages_origin is not None
        else "frame-src 'self'"
    )
    directives = [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self' data: blob:",
        "media-src 'self' blob:",
        "connect-src 'self'",
        "worker-src 'self' blob:",
        frame_src,
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'self'",
    ]
    return "; ".join(directives)


def _pages_site(port, upstream, origins, kit):
    policy = [
        f"header >{key} {json.dumps(value)}"
        for key, value in isolation_headers(*origins).items()
    ]
    return [
        "",
        f"http://:{port} {{",
        f"\tbind {LOOPBACK}",
        "\troute {",
        *(f"\t\t{line}" for line in policy),
        "\t\theader ?Cache-Control no-cache",
        "\t\t@write not method GET HEAD",
        "\t\thandle @write {",
        '\t\t\theader Allow "GET, HEAD"',
        '\t\t\trespond "Method not allowed" 405',
        "\t\t}",
        # The page kit: committed files, no listing; fonts load as CORS from opaque pages.
        "\t\thandle_path /_kit/* {",
        f"\t\t\troot * {json.dumps(str(kit), ensure_ascii=False)}",
        "\t\t\theader Access-Control-Allow-Origin null",
        '\t\t\theader /v1/katex-* Cache-Control "public, max-age=31536000, immutable"',
        "\t\t\tencode zstd gzip",
        # Not file_server `hide .*`: it matches every path component, so it would hide
        # the whole kit in a checkout under `.worktrees/`.
        "\t\t\t@dotfile path_regexp /\\.",
        "\t\t\terror @dotfile 404",
        "\t\t\tfile_server",
        "\t\t}",
        "\t\t@pages path /p/* /a/* /s/*",
        f"\t\treverse_proxy @pages {LOOPBACK}:{upstream} {{",
        f"\t\t\theader_up {PAGES_DISPATCH} 1",
        "\t\t\theader_up -Cookie",
        "\t\t\theader_up -Tailscale-User-Login",
        "\t\t\theader_up -Tailscale-User-Name",
        "\t\t\theader_up -Tailscale-User-Profile-Pic",
        "\t\t}",
        '\t\trespond "Not found" 404',
        "\t}",
        "\thandle_errors {",
        *(f"\t\t{line}" for line in policy),
        "\t\theader Cache-Control no-cache",
        '\t\trespond "Pages unavailable" {err.status_code}',
        "\t}",
        "}",
    ]


def caddyfile(
    manifests: list[Manifest],
    port: int,
    repo: Path,
    *,
    environ: Mapping[str, str] = os.environ,
) -> str:
    ports = listener_ports(manifests, port, environ)
    admin, isolated = ports.admin, ports.pages
    origins = (
        pages_origins(environ.get("NM_PAGES_ORIGIN", ""))
        if isolated is not None
        else None
    )
    csp = main_csp(origins[0] if origins is not None else None)
    lines = [
        "{",
        "\tauto_https off",
        f"\tadmin {'off' if admin is None else f'{LOOPBACK}:{admin}'}",
    ]
    if isolated is not None:
        lines += [
            f"\tservers {LOOPBACK}:{isolated} {{",
            "\t\tname pages",
            "\t}",
        ]
    lines += [
        "\tlog {",
        f"\t\toutput file {json.dumps(str(log_dir(environ=environ) / 'caddy.log'), ensure_ascii=False)} {{",
        "\t\t\troll_size 5MiB",
        "\t\t\troll_keep 3",
        "\t\t}",
        # Caddy error logs include request URI and headers; keep URI
        # (queries/tokens) and tailnet identity out.
        "\t\tformat filter {",
        "\t\t\twrap json",
        "\t\t\trequest>uri delete",
        *(
            f"\t\t\trequest>headers>Tailscale-User-{name} delete"
            for name in ("Login", "Name", "Profile-Pic")
        ),
        "\t\t}",
        # Caddy error logs include the request URI, which can carry a token.
        *(["\t\texclude http.log.error.pages"] if isolated is not None else []),
        "\t}",
    ]
    lines += [
        "}",
        "",
        f"http://:{port} {{",
        f"\tbind {LOOPBACK}",
        # Not deferred, so an upstream CSP (raw `sandbox`) is added, not replaced.
        f"\theader Content-Security-Policy {json.dumps(csp)}",
        # Caddy leaves 206 ranges unencoded; full raw artifact downloads stay unencoded
        # too, so they keep Content-Length and Accept-Ranges (size shown, resumable).
        "\t@encodable not path /artifacts/api/files/*/raw",
        "\tencode @encodable zstd gzip",
        "\troute {",
    ]
    if any(service.name == "agent" for service in manifests):
        lines.append("\t\trespond /agent/api/mcp 404")
    # Services serve only JSON; every other path is a page of the web app.
    # Exact matchers, so /hello/apix and /hello-extra stay with the web app.
    for index, service in enumerate(sorted(manifests, key=lambda m: -len(m.route))):
        if service.route != "/":
            matcher = f"@service{index}"
            api = f"{service.route}/api"
            lines += [
                f"\t\t{matcher} path {api} {api}/* {service.route}/healthz",
                f"\t\thandle {matcher} {{",
                *(
                    [
                        f"\t\t\treverse_proxy {LOOPBACK}:{service.port} {{",
                        f"\t\t\t\theader_up -{PAGES_DISPATCH}",
                        "\t\t\t}",
                    ]
                    if service.name == "artifacts"
                    # The mcp service refuses loopback-only keys on requests that
                    # carry this header; Caddy overwrites any client-sent value.
                    else [
                        f"\t\t\treverse_proxy {LOOPBACK}:{service.port} {{",
                        "\t\t\t\theader_up X-NM-Gateway 1",
                        "\t\t\t}",
                    ]
                    if service.name == "mcp"
                    else [
                        f"\t\t\treverse_proxy {LOOPBACK}:{service.port}",
                    ]
                ),
                "\t\t}",
            ]
        elif service.name == "dashboard":
            lines += [
                "\t\t@dashboard path /api /api/* /healthz",
                "\t\thandle @dashboard {",
                f"\t\t\treverse_proxy {LOOPBACK}:{service.port}",
                "\t\t}",
                f"\t\troot * {json.dumps(str(repo.resolve() / 'web/dist'), ensure_ascii=False)}",
                "\t\thandle /assets/* {",
                '\t\t\theader Cache-Control "public, max-age=31536000, immutable" {',
                "\t\t\t\tmatch status 2xx 304",
                "\t\t\t}",
                # The web build writes max-level sidecars; `encode` skips a response
                # that already has a Content-Encoding.
                "\t\t\tfile_server {",
                "\t\t\t\tprecompressed zstd br gzip",
                "\t\t\t}",
                "\t\t}",
                "\t\thandle {",
                "\t\t\troute {",
                "\t\t\t\ttry_files {path} /index.html",
                "\t\t\t\t@revalidate path / /index.html /sw.js /manifest.webmanifest",
                "\t\t\t\theader @revalidate Cache-Control no-cache",
                "\t\t\t\theader /manifest.webmanifest Content-Type application/manifest+json",
                "\t\t\t\tfile_server",
                "\t\t\t}",
                "\t\t}",
            ]
        else:
            raise ValueError("the root route is reserved for the dashboard")
    if not any(service.route == "/" for service in manifests):
        lines += ['\t\trespond "Not found" 404']
    lines += ["\t}", "}"]
    if isolated is not None and origins is not None:
        upstream = next(
            service.port for service in manifests if service.name == "artifacts"
        )
        lines += _pages_site(
            isolated,
            upstream,
            origins,
            repo.resolve() / "web/kit",
        )
    return "\n".join([*lines, ""])


def module_name(name: str) -> str:
    return "nm_svc_" + name.replace("-", "_")


def service_args(repo: Path, service: Manifest) -> list[str]:
    return [
        str(repo / ".venv/bin/python"),
        "-m",
        "uvicorn",
        f"{module_name(service.name)}.app:app",
        "--host",
        LOOPBACK,
        "--port",
        str(service.port),
        "--no-access-log",
        "--timeout-graceful-shutdown",
        "3",
    ]


def label(name: str) -> str:
    return f"dev.neenmachine.{name}"


def log_paths(log_dir: Path, name: str) -> tuple[Path, Path]:
    return log_dir / f"{name}.out.log", log_dir / f"{name}.err.log"


def agent_plist(
    name: str,
    args: list[str],
    repo: Path,
    log_dir: Path,
    env: dict[str, str],
) -> bytes:
    stdout, stderr = log_paths(log_dir, name)
    return plistlib.dumps(
        {
            "Label": label(name),
            "ProgramArguments": args,
            "WorkingDirectory": str(repo),
            "EnvironmentVariables": env,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "RunAtLoad": True,
            "StandardOutPath": str(stdout),
            "StandardErrorPath": str(stderr),
        }
    )


def service_plist(
    service: Manifest,
    repo: Path,
    logs: Path,
    data: Path,
    home: Path,
    exported: dict[str, str],
) -> bytes:
    env = {key: value for key, value in exported.items() if key.startswith("NM_")}
    if service.name == "agent":
        env = {k: v for k, v in env.items() if k in {"NM_ALLOWED_LOGINS"}}
        env["PATH"] = agent.SERVICE_PATH
    elif "PATH" in exported:
        env["PATH"] = exported["PATH"]
    env.update(NM_HOME=str(home), NM_LOG_DIR=str(logs), NM_DATA_DIR=str(data))
    return agent_plist(service.name, service_args(repo, service), repo, logs, env)
