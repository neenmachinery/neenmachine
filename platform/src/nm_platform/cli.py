"""Manage this checkout's services in the current user's launchd GUI domain."""

import argparse
import hashlib
import os
import plistlib
import re
import shutil
import subprocess
import sys
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile

from nm_core.config import data_dir, load_env, log_dir
from nm_core.manifest import LOOPBACK, Manifest, discover

from .render import ADMIN_PORT, agent_plist, caddyfile, label, log_paths, service_args
from .scaffold import create, next_port

REPO = Path(__file__).resolve().parents[3]


def local_path(path: Path, root: Path) -> Path:
    if not path.is_absolute():
        path = REPO / path
    if not path.is_relative_to(root) or path.resolve() != path:
        raise ValueError(f"expected a local path under {root}: {path}")
    return path


def replace(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(content)
            file.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def tool(name: str) -> str:
    executable = shutil.which(name)
    if not executable:
        raise ValueError(f"install {name} first")
    return str(Path(executable).resolve())


class Jobs:
    def __init__(self, agents: Path):
        self.agents = agents
        self.domain = f"gui/{os.getuid()}"
        self.call("print", self.domain, stdout=subprocess.DEVNULL, check=True)

    @staticmethod
    def call(*args, check=True, **kwargs):
        return subprocess.run(
            ["/bin/launchctl", *args], check=check, text=True, **kwargs
        )

    def inspect(self, name: str) -> tuple[Path, str | None]:
        path = local_path(self.agents / f"{label(name)}.plist", self.agents)
        if path.exists():
            with path.open("rb") as file:
                job = plistlib.load(file)
            if job.get("WorkingDirectory") != str(REPO) or job.get("Label") != label(
                name
            ):
                raise ValueError(f"not an agent owned by this checkout: {path}")
        result = self.call("print", self.target(name), check=False, capture_output=True)
        if result.returncode:
            if "Could not find service" not in result.stderr:
                raise ValueError(
                    f"could not inspect {label(name)}: {result.stderr.strip()}"
                )
            return path, None
        if not path.exists() or f"\n\tpath = {path}\n" not in result.stdout:
            raise ValueError(f"not an agent loaded from this checkout: {label(name)}")
        match = re.search(r"^\tstate = (.+)$", result.stdout, re.MULTILINE)
        return path, match[1] if match else "loaded"

    def target(self, name: str) -> str:
        return f"{self.domain}/{label(name)}"

    def up(self, name: str, path: Path, state: str | None, content: bytes):
        if path.exists() and path.read_bytes() == content and state is not None:
            if state != "running":
                self.call("kickstart", self.target(name), check=True)
            return
        self.down(name, state)
        replace(path, content)
        self.call("bootstrap", self.domain, str(path), check=True)

    def down(self, name: str, state: str | None):
        if state is not None:
            self.call("bootout", self.target(name), check=True)


def health(service: Manifest) -> str:
    connection = HTTPConnection(LOOPBACK, service.port, timeout=1)
    try:
        connection.request("GET", f"{service.route.rstrip('/')}/healthz")
        return "ok" if connection.getresponse().status == 200 else "failed"
    except (OSError, HTTPException):
        return "failed"
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(prog="nm")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new").add_argument("name")
    for command in ("up", "down"):
        commands.add_parser(command).add_argument("name", nargs="?")
    commands.add_parser("status")
    logs = commands.add_parser("logs")
    logs.add_argument("name")
    logs.add_argument("-f", action="store_true")
    try:
        run(parser.parse_args())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"nm: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def run(args: argparse.Namespace) -> None:
    if os.getuid() == 0:
        raise ValueError("run as your user, not root")
    home = Path.home().resolve()
    nm_home = local_path(Path(os.environ.get("NM_HOME") or REPO).expanduser(), home)
    local_path(nm_home / ".env", nm_home)
    os.environ["NM_HOME"] = str(nm_home)
    load_env(REPO)

    services = local_path(REPO / "services", REPO)
    for path in services.glob("*/service.toml"):
        local_path(path, services)
    manifests = {m.name: m for m in discover(REPO)}
    if "caddy" in manifests:
        raise ValueError("service name 'caddy' is reserved")

    command = args.command
    name = getattr(args, "name", None)
    if command == "new":
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError("service name must be a lowercase slug")
        if name in {"dashboard", "caddy"} or name in manifests:
            raise ValueError(f"service name {name!r} is already in use or reserved")
        if any(m.route.lower() == f"/{name}" for m in manifests.values()):
            raise ValueError(f"route /{name} is already in use")
    elif (
        name is not None
        and name not in manifests
        and (command, name) != ("logs", "caddy")
    ):
        raise ValueError(f"unknown service {name!r}")

    if command in {"up", "new"}:
        gateway_port = int(os.environ.get("NM_GATEWAY_PORT") or 8080)
        reserved = {gateway_port, ADMIN_PORT}
        if not 1 <= gateway_port <= 65535 or gateway_port == ADMIN_PORT:
            raise ValueError(
                "NM_GATEWAY_PORT must be a port other than the Caddy admin port"
            )
        if reserved.intersection(m.port for m in manifests.values()):
            raise ValueError("a service port conflicts with a Caddy port")
        uv = [tool("uv"), "--directory", str(REPO), "--project", str(REPO)]
        uv_env = os.environ | {
            "UV_PROJECT_ENVIRONMENT": str(local_path(REPO / ".venv", REPO)),
        }
        uv_env.pop("VIRTUAL_ENV", None)
        for filename in ("pyproject.toml", "uv.lock"):
            local_path(REPO / filename, REPO)

    if command == "new":
        directory = local_path(services / name, services)
        port = next_port(reserved | {m.port for m in manifests.values()})
        services.mkdir(exist_ok=True)
        package = create(directory, name, port)
        subprocess.run(
            [*uv, "add", "--workspace", "--no-sync", package],
            cwd=REPO,
            env=uv_env,
            check=True,
        )
        print(f"created services/{name} at /{name} on port {port}")
        return

    if command in {"up", "logs"}:
        logs = local_path(log_dir(), home)
    if command == "logs":
        paths = [local_path(path, logs) for path in log_paths(logs, name)]
        paths = [path for path in paths if path.is_file()]
        if not paths:
            raise ValueError(f"no logs for {name!r} in {logs}")
        follow = ["-F"] if args.f else []
        subprocess.run(["/usr/bin/tail", "-n", "100", *follow, *paths], check=True)
        return

    agents = local_path(home / "Library/LaunchAgents", home)
    jobs = Jobs(agents)
    names = [name] if name else list(manifests)
    if command == "up" or not name:
        names.append("caddy")
    inspected = {job: jobs.inspect(job) for job in names}
    if command == "down":
        for job in reversed(names):
            path, state = inspected[job]
            jobs.down(job, state)
            path.unlink(missing_ok=True)
        return
    if command == "status":
        for job in names:
            state = inspected[job][1] or "not loaded"
            suffix = f"; healthz: {health(manifests[job])}" if job in manifests else ""
            print(f"{job}: {state}{suffix}")
        return

    caddy = tool("caddy")
    state_dir = local_path(REPO / ".nm", REPO)
    config = local_path(state_dir / "Caddyfile", state_dir)
    caddy_data = local_path(state_dir / "caddy-data", state_dir)
    caddy_config = local_path(state_dir / "caddy-config", state_dir)
    data = local_path(data_dir(), home)
    for name in names:
        for path in log_paths(logs, name):
            local_path(path, logs)
            if path.exists() and not path.is_file():
                raise ValueError(f"not a log file: {path}")
    content = caddyfile(list(manifests.values()), gateway_port).encode()
    subprocess.run([*uv, "sync"], cwd=REPO, env=uv_env, check=True)
    for directory in (agents, logs, data, state_dir):
        directory.mkdir(parents=True, exist_ok=True)
    if not config.exists() or config.read_bytes() != content:
        replace(config, content)
    env = {"NM_HOME": str(nm_home), "NM_LOG_DIR": str(logs), "NM_DATA_DIR": str(data)}
    if "NM_TZ" in os.environ:
        env["NM_TZ"] = os.environ["NM_TZ"]
    for name in names:
        if name == "caddy":
            arguments = [
                caddy,
                "run",
                "--config",
                str(config),
                "--adapter",
                "caddyfile",
            ]
            environment = {
                "XDG_DATA_HOME": str(caddy_data),
                "XDG_CONFIG_HOME": str(caddy_config),
                # A config change replaces this job even when the path is unchanged.
                "NM_CADDY_CONFIG_SHA256": hashlib.sha256(content).hexdigest(),
            }
        else:
            arguments, environment = service_args(REPO, manifests[name]), env
        jobs.up(
            name,
            *inspected[name],
            agent_plist(name, arguments, REPO, logs, environment),
        )


if __name__ == "__main__":
    sys.exit(main())
