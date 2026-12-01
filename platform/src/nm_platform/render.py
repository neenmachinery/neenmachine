"""Render launchd jobs and the single local Caddy gateway."""

import plistlib
from pathlib import Path

from nm_core.manifest import LOOPBACK, Manifest

ADMIN_PORT = 2019


def caddyfile(manifests: list[Manifest], port: int) -> str:
    lines = [
        "{",
        "\tauto_https off",
        f"\tadmin {LOOPBACK}:{ADMIN_PORT}",
        "}",
        "",
        f"http://{LOOPBACK}:{port} {{",
        f"\tbind {LOOPBACK}",
        "\troute {",
    ]
    # A bare prefix wildcard also matches siblings such as /tts-extra.
    for index, service in enumerate(sorted(manifests, key=lambda m: -len(m.route))):
        if service.route != "/":
            matcher = f"@service{index}"
            lines += [
                f"\t\t{matcher} path {service.route} {service.route}/*",
                f"\t\thandle {matcher} {{",
            ]
        elif service.name == "dashboard":
            lines += ["\t\thandle {"]
        else:
            raise ValueError("the root route is reserved for the dashboard")
        lines += [f"\t\t\treverse_proxy {LOOPBACK}:{service.port}", "\t\t}"]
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
