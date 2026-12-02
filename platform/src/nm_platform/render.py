"""Render launchd jobs and the single local Caddy gateway."""

import json
import os
import plistlib
from pathlib import Path

from nm_core.manifest import LOOPBACK, Manifest


def admin_port() -> int | None:
    """The Caddy admin port, or None for `off`. 2019 is the live gateway's."""
    value = os.environ.get("NM_CADDY_ADMIN_PORT") or "2019"
    if value == "off":
        return None
    if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 65535:
        raise ValueError("NM_CADDY_ADMIN_PORT must be a port number or off")
    return int(value)


def caddyfile(manifests: list[Manifest], port: int, repo: Path) -> str:
    admin = admin_port()
    lines = [
        "{",
        "\tauto_https off",
        f"\tadmin {'off' if admin is None else f'{LOOPBACK}:{admin}'}",
        "}",
        "",
        f"http://:{port} {{",
        f"\tbind {LOOPBACK}",
        # Caddy leaves 206 ranges unencoded; full raw artifact downloads stay unencoded
        # too, so they keep Content-Length and Accept-Ranges (size shown, resumable).
        "\t@encodable not path /artifacts/api/files/*/raw",
        "\tencode @encodable zstd gzip",
        "\troute {",
    ]
    # Services serve only JSON; every other path is a page of the web app.
    # Exact matchers, so /hello/apix and /hello-extra stay with the web app.
    for index, service in enumerate(sorted(manifests, key=lambda m: -len(m.route))):
        if service.route != "/":
            matcher = f"@service{index}"
            api = f"{service.route}/api"
            lines += [
                f"\t\t{matcher} path {api} {api}/* {service.route}/healthz",
                f"\t\thandle {matcher} {{",
                f"\t\t\treverse_proxy {LOOPBACK}:{service.port}",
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
                "\t\t\tfile_server",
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
    return "\n".join([*lines, "\t}", "}", ""])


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
    if "PATH" in exported:
        env["PATH"] = exported["PATH"]
    env.update(NM_HOME=str(home), NM_LOG_DIR=str(logs), NM_DATA_DIR=str(data))
    return agent_plist(service.name, service_args(repo, service), repo, logs, env)
