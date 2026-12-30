"""Manage this checkout's services in the current user's launchd GUI domain."""

import argparse
import getpass
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import nullcontext, redirect_stdout
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import NoReturn

from nm_core.agent import ACCOUNT_PROVIDERS
from nm_core.backup import create_backup
from nm_core.config import DEPLOY, data_dir, is_deploy_checkout, load_env, log_dir
from nm_core.errors import SafeError
from nm_core.logging import private_log_dir
from nm_core.manifest import LOOPBACK, Manifest, discover
from nm_core.runs import Runs

from . import agent_status, agent_zeta, documents_key, mcp_env, media_init
from .doctor import doctor
from .ports import admin_port, gateway_port, listener_ports
from .render import (
    WEB_BUILD_STAMP,
    agent_plist,
    caddyfile,
    label,
    log_paths,
    service_plist,
)
from .scaffold import create, next_port, register
from .serve import expose, gateway_origin, unexpose

REPO = Path(__file__).resolve().parents[3]
# Default-deny: every other command may change live state and runs only from DEPLOY.
READ_ONLY = {"new", "status", "doctor", "runs", "logs"}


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
    # Keep the PATH symlink: a versioned target breaks on package upgrades.
    return str(Path(executable).absolute())


def activation_args(domain: str, name: str, path: Path, loaded: bool) -> list[str]:
    if loaded:
        return ["kickstart", "-k", f"{domain}/{label(name)}"]
    return ["bootstrap", domain, str(path)]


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
        result = self._print_job(name)
        if result is None:
            return path, None
        if not path.exists():
            raise FileNotFoundError(
                f"plist not installed for loaded job: {label(name)}"
            )
        if f"\n\tpath = {path}\n" not in result.stdout:
            raise ValueError(f"not an agent loaded from this checkout: {label(name)}")
        match = re.search(r"^\tstate = (.+)$", result.stdout, re.MULTILINE)
        return path, match[1] if match else "loaded"

    def target(self, name: str) -> str:
        return f"{self.domain}/{label(name)}"

    def _print_job(
        self, name: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str] | None:
        result = self.call(
            "print",
            self.target(name),
            check=False,
            capture_output=True,
            timeout=timeout,
        )
        if result.returncode:
            if "Could not find service" in result.stderr:
                return None
            raise ValueError(
                f"could not inspect {label(name)}: {result.stderr.strip()}"
            )
        return result

    def _wait_for_unload(self, name: str) -> None:
        # bootout can return before the service disappears from the domain.
        deadline = time.monotonic() + 10
        message = f"timed out waiting for {label(name)} to unload after bootout"
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = self._print_job(name, timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(message) from exc
            if result is None:
                return
            time.sleep(min(0.1, remaining))
        raise TimeoutError(message)

    def up(
        self,
        name: str,
        path: Path,
        state: str | None,
        content: bytes,
        *,
        reload: list[str] | None = None,
    ) -> None:
        if not path.exists() or path.read_bytes() != content:
            # launchd only reads changed plist settings at bootstrap.
            self.down(name, state)
            replace(path, content)
            state = None
        if state == "running" and reload is not None:
            subprocess.run(reload, check=True)
        else:
            self.call(*activation_args(self.domain, name, path, state is not None))

    def down(self, name: str, state: str | None) -> None:
        if state is None:
            return
        result = self.call(
            "bootout", self.target(name), check=False, capture_output=True
        )
        # A job unloaded after inspect is already stopped.
        if result.returncode and self._print_job(name) is not None:
            raise ValueError(f"could not stop {label(name)}: {result.stderr.strip()}")
        self._wait_for_unload(name)


def health(service: Manifest, *, timeout: float = 1) -> str:
    connection = HTTPConnection(LOOPBACK, service.port, timeout=timeout)
    try:
        connection.request("GET", f"{service.route.rstrip('/')}/healthz")
        return "ok" if connection.getresponse().status == 200 else "failed"
    except OSError, HTTPException:
        return "failed"
    finally:
        connection.close()


# Commands that read a secret: a rejected argument may be one, so their
# parse errors never echo the arguments.
_REDACTED_ERRORS = {
    "documents-key": (
        "nm: documents-key: invalid arguments; expected one of "
        "status, init, restore, acknowledge-recovery "
        "(never pass keys on the command line)\n"
    ),
    "agent-github-token": (
        "nm: agent-github-token: takes no arguments; it reads the token from a "
        "hidden prompt or stdin (never pass tokens on the command line)\n"
    ),
}


class _NMArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that never echoes rejected tokens of secret commands."""

    def parse_args(self, args=None, namespace=None):
        argv = sys.argv[1:] if args is None else list(args)
        self._redacted_command = argv[0] if argv else None
        return super().parse_args(args, namespace)

    def error(self, message: str) -> NoReturn:
        for command, text in _REDACTED_ERRORS.items():
            if (
                getattr(self, "_redacted_command", None) == command
                or f" {command} " in f"{self.prog} "
            ):
                self.exit(2, text)
        super().error(message)


def _is_read_only(args: argparse.Namespace) -> bool:
    if args.command in READ_ONLY:
        return True
    return (
        args.command == "documents-key"
        and getattr(args, "documents_key_action", None) == "status"
    )


def parser() -> argparse.ArgumentParser:
    parser = _NMArgumentParser(prog="nm")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new").add_argument("name")
    for command in ("up", "down"):
        commands.add_parser(command).add_argument("name", nargs="?")
    login = commands.add_parser(
        "agent-login", help="sign in to the private agent account store"
    )
    login.add_argument("provider", choices=ACCOUNT_PROVIDERS)
    login.add_argument("--account")
    commands.add_parser(
        "agent-relay-enroll",
        help="enroll the agent's zeta in relay; reads the token from a hidden prompt or stdin",
    ).add_argument("--machine", required=True, help="machine slug")
    commands.add_parser(
        "agent-mcp-secret",
        help="set one MCP secret for the agent engine; reads the value from a hidden prompt or stdin",
    ).add_argument("name", help="the variable a server names as ${NAME}")
    commands.add_parser(
        "agent-github-token",
        help="set the agent's GitHub token for code proposals; reads it from a hidden prompt or stdin",
    )
    commands.add_parser(
        "agent-memory-profile",
        help="switch the stopped agent's memory to the messaging profile",
    )
    doc_key = commands.add_parser(
        "documents-key",
        help="manage the documents vault master key (mutations are deploy-only)",
    )
    doc_key_actions = doc_key.add_subparsers(dest="documents_key_action", required=True)
    doc_key_actions.add_parser(
        "status",
        help="show metadata-only documents vault key and recovery status (read-only)",
        description="show metadata-only documents vault key and recovery status (read-only)",
    )
    doc_key_actions.add_parser(
        "init",
        help=(
            "generate a new vault master key in Keychain and print the one-time "
            "recovery value to the terminal (deploy-only)"
        ),
        description=(
            "generate a new vault master key in Keychain and print the one-time "
            "recovery value to the terminal (deploy-only)"
        ),
    )
    doc_key_actions.add_parser(
        "restore",
        help=(
            "restore a vault master key into Keychain from a hidden prompt or one "
            "stdin line, never argv (deploy-only)"
        ),
        description=(
            "restore a vault master key into Keychain from a hidden prompt or one "
            "stdin line, never argv (deploy-only)"
        ),
    )
    doc_key_actions.add_parser(
        "acknowledge-recovery",
        help=(
            "record operator confirmation that the offline recovery key was saved "
            "(state only, not proof of an offline copy) and enable vault readiness "
            "(deploy-only)"
        ),
        description=(
            "record operator confirmation that the offline recovery key was saved "
            "(state only, not proof of an offline copy) and enable vault readiness "
            "(deploy-only)"
        ),
    )
    commands.add_parser(
        "media-init",
        help="verify or initialize the mounted media root and fixed layout directories (deploy-only)",
    ).add_argument(
        "--verify-only",
        action="store_true",
        help="verify mounted volume identity and fixed layout without mutating anything",
    )
    commands.add_parser("status")
    commands.add_parser("backup", help="back up service databases to NM_BACKUP_DIR")
    commands.add_parser(
        "doctor", help="check deployment trust and configuration"
    ).add_argument(
        "--json",
        action="store_true",
        help='print only {"failed": [names of failing checks]}',
    )
    commands.add_parser(
        "expose", help="reset Serve and share gateway and pages on the tailnet"
    )
    commands.add_parser(
        "unexpose", help="reset all Serve mappings on this host together"
    )
    runs = commands.add_parser("runs", help="show recent run receipts")
    runs.add_argument("service")
    runs.add_argument("--limit", type=int, default=20)
    logs = commands.add_parser("logs")
    logs.add_argument("name")
    logs.add_argument("-f", action="store_true")
    return parser


def main() -> int:
    try:
        return run(parser().parse_args()) or 0
    except (
        OSError,
        ValueError,
        SafeError,
        sqlite3.Error,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"nm: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def run(args: argparse.Namespace) -> int | None:
    if os.getuid() == 0:
        raise ValueError("run as your user, not root")
    # Snapshot exports before load_env adds settings and secrets from .env.
    exported = dict(os.environ) if args.command == "up" else {}
    home = Path.home().resolve()
    if not _is_read_only(args):
        require_deploy_checkout(home)
    nm_home = local_path(Path(os.environ.get("NM_HOME") or REPO).expanduser(), home)
    local_path(nm_home / ".env", nm_home)
    os.environ["NM_HOME"] = str(nm_home)
    if args.command != "doctor":
        load_env(REPO)

    if args.command == "documents-key":
        return documents_key.run_command(
            args.documents_key_action, local_path(data_dir(), home)
        )

    if args.command == "media-init":
        return media_init.run_command(verify_only=args.verify_only)

    if args.command == "agent-login":
        return agent_zeta.login(
            REPO, local_path(data_dir(), home), args.provider, args.account
        )

    if args.command == "agent-relay-enroll":
        return agent_zeta.relay_enroll(
            REPO,
            local_path(data_dir(), home),
            args.machine,
            gateway_origin(os.environ),
        )

    if args.command == "agent-mcp-secret":
        mcp_env.check_name(args.name)
        value = (
            getpass.getpass(f"value for {args.name} (hidden): ")
            if sys.stdin.isatty()
            else sys.stdin.readline().removesuffix("\n")
        )
        agent_zeta.mcp_secret(local_path(data_dir(), home), args.name, value)
        print(f"agent: saved {args.name}; run bin/nm up agent to load it")
        return

    if args.command == "agent-github-token":
        value = (
            getpass.getpass("GitHub token (hidden): ")
            if sys.stdin.isatty()
            else sys.stdin.readline().removesuffix("\n")
        )
        agent_zeta.github_token(local_path(data_dir(), home), value)
        print("agent: saved the GitHub token; run bin/nm up agent to use it")
        return

    if args.command == "agent-memory-profile":
        jobs = Jobs(local_path(home / "Library/LaunchAgents", home))
        return agent_zeta.memory_profile(
            REPO, local_path(data_dir(), home), jobs.inspect(agent_zeta.NAME)[1]
        )

    if args.command == "unexpose":
        unexpose(os.environ)
        return

    services = local_path(REPO / "services", REPO)
    for path in services.glob("*/service.toml"):
        local_path(path, services)
    manifests = {m.name: m for m in discover(REPO)}
    if agent_zeta.NAME in manifests:
        raise ValueError("service name 'agent-zeta' is reserved")
    if "caddy" in manifests:
        raise ValueError("service name 'caddy' is reserved")

    match args.command:
        case "new":
            _new(args.name, manifests, services)
        case "up":
            _up(args.name, manifests, home, nm_home, exported)
        case "down":
            _down(args.name, manifests, home)
        case "status":
            _status(manifests, home)
        case "backup":
            print(f"backup: {create_backup(manifests.values())}")
        case "doctor":
            state_dir = local_path(REPO / ".nm", REPO)
            config = local_path(state_dir / "Caddyfile", state_dir)
            failed: list[str] = []
            # The names alone carry no values, paths, or hostnames; the details stay out.
            with redirect_stdout(io.StringIO()) if args.json else nullcontext():
                code = doctor(
                    REPO,
                    nm_home,
                    manifests,
                    config,
                    lambda: (
                        Jobs(local_path(home / "Library/LaunchAgents", home)).inspect
                    ),
                    failed,
                )
            if args.json:
                print(json.dumps({"failed": failed}))
            return code
        case "runs":
            _selected(args.service, manifests)
            _runs(manifests[args.service], args.limit, home)
        case "logs":
            _logs(args.name, args.f, manifests, home)
        case "expose":
            expose(manifests, os.environ)


def require_deploy_checkout(home: Path) -> None:
    if not is_deploy_checkout(REPO):
        raise ValueError(
            f"only the deploy checkout {home / DEPLOY} may change live state; "
            f"this is {REPO}"
        )


def _uv(*args: str) -> None:
    uv = [tool("uv"), "--directory", str(REPO), "--project", str(REPO)]
    uv_env = os.environ | {
        "UV_PROJECT_ENVIRONMENT": str(local_path(REPO / ".venv", REPO)),
    }
    uv_env.pop("VIRTUAL_ENV", None)
    for filename in ("pyproject.toml", "uv.lock"):
        local_path(REPO / filename, REPO)
    subprocess.run([*uv, *args], cwd=REPO, env=uv_env, check=True)


def _new(name: str, manifests: dict[str, Manifest], services: Path) -> None:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ValueError("service name must be a lowercase slug")
    if name in {"dashboard", "caddy"} or name in manifests:
        raise ValueError(f"service name {name!r} is already in use or reserved")
    if any(m.route.lower() == f"/{name}" for m in manifests.values()):
        raise ValueError(f"route /{name} is already in use")

    directory = local_path(services / name, services)
    pages = local_path(REPO / "web/src/pages", REPO)
    routes = local_path(REPO / "web/src/main.tsx", REPO)
    registered = register(routes.read_text(encoding="utf-8"), name)
    ports = listener_ports(manifests.values(), gateway_port(os.environ), os.environ)
    port = next_port(ports.reserved)
    created = []
    try:
        if not services.exists():
            services.mkdir()
            created.append(services)
        package = create(directory, pages, name, port, created)
        _uv("add", "--workspace", "--no-sync", package)
        replace(routes, registered.encode())
    except OSError, ValueError, subprocess.CalledProcessError:
        for path in reversed(created):
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
        raise
    print(
        f"created services/{name} and web/src/pages/{name}.tsx at /{name} on port {port}"
    )


def _selected(name: str | None, manifests: dict[str, Manifest]) -> list[str]:
    if name is None:
        return list(manifests)
    if name not in manifests:
        raise ValueError(f"unknown service {name!r}")
    return [name]


def _down(selected: str | None, manifests: dict[str, Manifest], home: Path) -> None:
    names = _selected(selected, manifests)
    if "agent" in names:
        names.insert(0, agent_zeta.NAME)
    if selected is None:
        names.append("caddy")
    jobs = Jobs(local_path(home / "Library/LaunchAgents", home))
    inspected = {name: jobs.inspect(name) for name in names}
    for name in reversed(names):
        path, state = inspected[name]
        jobs.down(name, state)
        path.unlink(missing_ok=True)


def _status(manifests: dict[str, Manifest], home: Path) -> None:
    jobs = Jobs(local_path(home / "Library/LaunchAgents", home))
    names = [*manifests, "caddy"]
    if "agent" in manifests and is_deploy_checkout(REPO):
        names.append(agent_zeta.NAME)
    inspected = {name: jobs.inspect(name) for name in names}
    for name, (_, state) in inspected.items():
        suffix = f"; healthz: {health(manifests[name])}" if name in manifests else ""
        print(f"{name}: {state or 'not loaded'}{suffix}")
        if name == "agent" and suffix == "; healthz: ok":
            print(
                f"agent engine: {agent_status.describe(agent_status.read(manifests[name].port))}"
            )


def _runs(manifest: Manifest, limit: int, home: Path) -> None:
    directory = local_path(data_dir(), home) / manifest.name
    local_path(directory / f"{manifest.name}.db", directory.parent)
    receipts = Runs(manifest).recent(limit)
    if not receipts:
        print("no run receipts")
    for receipt in receipts:
        trigger = (
            f"schedule:{receipt.schedule!r}"
            if receipt.trigger == "schedule"
            else receipt.trigger
        )
        line = f"{receipt.id}  {receipt.queued_at}  {receipt.status}  {trigger}"
        if receipt.summary:
            line += f"  {receipt.summary!r}"
        if receipt.log_pointer:
            line += f"  log={receipt.log_pointer!r}"
        print(line)


def _logs(name: str, follow: bool, manifests: dict[str, Manifest], home: Path) -> None:
    if name not in {"caddy", agent_zeta.NAME}:
        _selected(name, manifests)
    logs = local_path(log_dir(), home)
    # launchd capture (startup errors, tracebacks) first, then the app log.
    files = (*log_paths(logs, name), logs / f"{name}.log")
    paths = [local_path(path, logs) for path in files]
    paths = [path for path in paths if path.is_file()]
    if not paths:
        raise ValueError(f"no logs for {name!r} in {logs}")
    flags = ["-F"] if follow else []
    subprocess.run(["/usr/bin/tail", "-n", "100", *flags, *paths], check=True)


def _web_tree_id(repo: Path) -> str | None:
    if not (repo / ".git").exists():
        return None
    git = shutil.which("git")
    if not git:
        return None
    try:
        status = subprocess.run(
            [
                git,
                "-C",
                str(repo),
                "status",
                "--porcelain",
                "--untracked-files=normal",
                "--",
                "web",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if status.returncode != 0 or status.stdout.strip():
            return None
        # Vite copies public assets even when Git ignores them.
        ignored_public = subprocess.run(
            [
                git,
                "-C",
                str(repo),
                "ls-files",
                "-z",
                "--others",
                "--ignored",
                "--exclude-standard",
                "--",
                "web/public",
            ],
            capture_output=True,
            check=False,
        )
        if ignored_public.returncode != 0 or ignored_public.stdout:
            return None
        tree = subprocess.run(
            [
                git,
                "-C",
                str(repo),
                "rev-parse",
                "--verify",
                "--quiet",
                "HEAD:web",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if tree.returncode != 0:
        return None
    return tree.stdout.strip() or None


def _web_build_key(repo: Path, bun: str) -> str | None:
    tree = _web_tree_id(repo)
    if tree is None:
        return None
    web = repo / "web"
    dotenv = {}
    try:
        version = subprocess.run(
            [bun, "--version"], cwd=web, capture_output=True, text=True, check=True
        ).stdout.strip()
        if not version:
            return None
        for path in web.iterdir():
            if path.name.startswith(".env"):
                if not stat.S_ISREG(path.stat().st_mode):
                    return None
                dotenv[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError, UnicodeDecodeError, subprocess.CalledProcessError:
        return None
    # Dotenv expansion can use any inherited variable, not just VITE_*.
    env = {
        name: value
        for name, value in os.environ.items()
        if dotenv or name.startswith("VITE_") or name in {"NODE_ENV", "MODE"}
    }
    inputs = json.dumps([tree, version, env, dotenv], sort_keys=True)
    return hashlib.sha256(inputs.encode()).hexdigest()


def _web_dist_inventory(dist: Path) -> dict[str, int] | None:
    files = {}
    pending = [dist]
    stamp = dist / WEB_BUILD_STAMP
    try:
        while pending:
            for path in pending.pop().iterdir():
                if path == stamp:
                    continue
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    files[path.relative_to(dist).as_posix()] = info.st_size
                else:
                    return None
    except OSError:
        return None
    return files if "index.html" in files else None


def _web_stamp_matches(dist: Path, key: str) -> bool:
    stamp = dist / WEB_BUILD_STAMP
    try:
        if not stat.S_ISREG(stamp.lstat().st_mode):
            return False
        record = json.loads(stamp.read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return False
    if not isinstance(record, dict) or record.get("key") != key:
        return False
    files = _web_dist_inventory(dist)
    return files is not None and record.get("files") == files


def _write_web_stamp(dist: Path, key: str) -> None:
    files = _web_dist_inventory(dist)
    if files is not None:
        stamp = json.dumps({"key": key, "files": files}, sort_keys=True)
        (dist / WEB_BUILD_STAMP).write_text(f"{stamp}\n", encoding="utf-8")


def _publish_web_dist(staged: Path, dist: Path) -> None:
    previous = staged.with_name("previous")
    try:
        if dist.exists():
            dist.rename(previous)
        staged.rename(dist)
    finally:
        if not dist.exists() and previous.exists():
            previous.rename(dist)


def _build_web() -> None:
    web = local_path(REPO / "web", REPO)
    dist = local_path(web / "dist", web)
    stamp = dist / WEB_BUILD_STAMP
    bun = tool("bun")
    key = _web_build_key(REPO, bun)
    if key is not None and _web_stamp_matches(dist, key):
        print("web build: unchanged, skipped")
        return

    # Keep the old bundle on failure, but require the next run to rebuild it.
    stamp.unlink(missing_ok=True)
    subprocess.run([bun, "install", "--frozen-lockfile"], cwd=web, check=True)
    # Stage outside web/ so the input recheck doesn't see our own output as dirty.
    with TemporaryDirectory(dir=REPO) as directory:
        staged = Path(directory) / "dist"
        subprocess.run(
            [bun, "run", "--bun", "build", "--outDir", str(staged)],
            cwd=web,
            check=True,
        )
        if key is not None and _web_build_key(REPO, bun) == key:
            _write_web_stamp(staged, key)
        _publish_web_dist(staged, dist)


def _up(
    selected: str | None,
    manifests: dict[str, Manifest],
    home: Path,
    nm_home: Path,
    exported: dict[str, str],
) -> None:
    names = _selected(selected, manifests)
    # The global web build and its dashboard API deploy together.
    if "dashboard" in manifests and "dashboard" not in names:
        names.insert(0, "dashboard")
    content = caddyfile(
        list(manifests.values()), gateway_port(os.environ), REPO
    ).encode()
    caddy = tool("caddy")
    agents = local_path(home / "Library/LaunchAgents", home)
    jobs = Jobs(agents)
    inspected = {name: jobs.inspect(name) for name in (*names, "caddy")}
    state_dir = local_path(REPO / ".nm", REPO)
    config = local_path(state_dir / "Caddyfile", state_dir)
    caddy_data = local_path(state_dir / "caddy-data", state_dir)
    caddy_config = local_path(state_dir / "caddy-config", state_dir)
    logs = local_path(log_dir(), home)
    data = local_path(data_dir(), home)
    for name in (*names, "caddy"):
        for path in log_paths(logs, name):
            local_path(path, logs)
            if path.exists() and not path.is_file():
                raise ValueError(f"not a log file: {path}")

    caddy_args = ["--config", str(config), "--adapter", "caddyfile"]
    gateway = agent_plist(
        "caddy",
        [caddy, "run", *caddy_args],
        REPO,
        logs,
        {"XDG_DATA_HOME": str(caddy_data), "XDG_CONFIG_HOME": str(caddy_config)},
    )
    plists = {
        name: service_plist(manifests[name], REPO, logs, data, nm_home, exported)
        for name in names
    }
    _uv("sync", "--locked")
    _build_web()
    for directory in (agents, data, state_dir):
        directory.mkdir(parents=True, exist_ok=True)
    private_log_dir()
    agent_failure = False
    if "agent" in plists:
        try:
            for path in log_paths(logs, agent_zeta.NAME):
                local_path(path, logs)
            agent_zeta.activate(
                REPO,
                tool("uv"),
                jobs,
                jobs.inspect(agent_zeta.NAME),
                data,
                logs,
                manifests["agent"].port,
                replace,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(
                f"agent: zeta provisioning or readiness failed: {exc}", file=sys.stderr
            )
            if selected == "agent":
                raise ValueError(f"could not activate pinned zeta: {exc}") from exc
            del plists["agent"]
            names.remove("agent")
            agent_failure = True
    if not config.exists() or config.read_bytes() != content:
        replace(config, content)
    for name, plist in plists.items():
        jobs.up(name, *inspected[name], plist)
    # Caddy skips an unchanged config. Reload even on retry after a failed activation.
    # Without an admin endpoint, launchd restarts the running gateway instead.
    admin = admin_port(os.environ)
    reload = [caddy, "reload", *caddy_args, "--address", f"{LOOPBACK}:{admin}"]
    jobs.up("caddy", *inspected["caddy"], gateway, reload=reload if admin else None)
    _wait_for_health(names, manifests)
    if agent_failure:
        raise ValueError("other services activated; agent was left unchanged")


def _wait_for_health(names: list[str], manifests: dict[str, Manifest]) -> None:
    pending = names.copy()
    deadline = time.monotonic() + 30
    while pending and time.monotonic() < deadline:
        for name in pending.copy():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if health(manifests[name], timeout=min(1, remaining)) == "ok":
                pending.remove(name)
        if pending:
            time.sleep(max(0, min(0.5, deadline - time.monotonic())))
    if pending:
        raise TimeoutError(f"timed out waiting for /healthz: {', '.join(pending)}")


if __name__ == "__main__":
    sys.exit(main())
