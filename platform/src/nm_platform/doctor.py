"""Read-only checks of a deployment's config files and supervisor state."""

import json
import os
import plistlib
import re
import stat
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.parsers.expat import ExpatError

from nm_core import agent_github
from nm_core.agent import mcp_env_path, zeta_environment
from nm_core.backup import latest_backup
from nm_core.config import data_dir as service_data_dir
from nm_core.config import load_env, read_env
from nm_core.github import GitHub, GitHubError
from nm_core.manifest import LOOPBACK, Manifest
from nm_core.pages import isolation_headers, pages_origins
from nm_core.storage_encryption import (
    check_storage_encryption,
    format_volume_encryption,
    provisioned_personal_capture_state,
)
from nm_core.webhooks import WEBHOOK_HTTPS

from . import (
    accounts_cli,
    agent_status,
    documents_key,
    mcp_env,
    mcp_status,
    media_doctor,
)
from .ports import GATEWAY_HTTPS, PAGES_HTTPS, gateway_port, listener_ports
from .render import service_args
from .serve import ServeMapping, ServePlan, serve_command, serve_plan, webhook_name


def _read_json(*command: str) -> dict:
    result = subprocess.run(command, check=True, capture_output=True, timeout=10)
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def _loopback(address: str) -> bool:
    return bool(re.fullmatch(rf"{re.escape(LOOPBACK)}:[0-9]+", address))


# Tailscale Serve terminates HTTPS in its root-owned network extension, which
# netstat names `io.tailscale.ipn` (process names are cut at 16 characters).
# Allow its Serve and Funnel HTTPS listeners on reserved ports; check mappings
# separately.
SERVE_PROCESS = "io.tailscale.ipn"
SERVE_HTTPS = {GATEWAY_HTTPS, PAGES_HTTPS, WEBHOOK_HTTPS}
# One macOS `netstat -anv -p tcp` LISTEN row: local `<host>.<port>`, then the
# `process:pid` column when present (an unparsed process is still checked).
_LISTEN_ROW = re.compile(
    r"tcp\S*\s+\d+\s+\d+\s+(?P<host>\S+)\.(?P<port>\d+)\s+\S+\s+LISTEN\b"
    r"(?:\s+(?:\d+\s+){4}(?P<command>\S.*?):(?P<pid>\d+)\s+[0-9a-f]{5}\s)?"
)


def _listen_table() -> str:
    # netstat, unlike lsof without root, also lists root-owned listeners.
    return subprocess.run(
        ("netstat", "-anv", "-p", "tcp"),
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout


def exposed_listeners(table: str, ports: set[int]) -> list[str]:
    """Find non-loopback listeners on reserved ports, except Tailscale Serve HTTPS."""
    rows = [row for line in table.splitlines() if (row := _LISTEN_ROW.match(line))]
    if not rows:
        # The gateway always listens, so no rows means netstat output changed.
        raise ValueError("could not parse any TCP listener from netstat")
    offenders = []
    for row in rows:
        host, port = row["host"], int(row["port"])
        command, pid = row["command"] or "unknown", row["pid"] or "?"
        if (
            port not in ports
            or host in {LOOPBACK, "::1"}
            or (command == SERVE_PROCESS and port in SERVE_HTTPS)
        ):
            continue
        host = f"[{host}]" if ":" in host else host
        offenders.append(f"not loopback: pid {pid} {command} {host}:{port}")
    return offenders


def _caddy_loopback(config: dict) -> bool:
    if config["apps"].keys() != {"http"} or config["admin"].get("remote"):
        return False
    servers = config["apps"]["http"]["servers"]
    return (
        (config["admin"].get("disabled") or _loopback(config["admin"]["listen"]))
        and bool(servers)
        and all(
            server["automatic_https"]["disable"] is True
            and isinstance(server["listen"], list)
            and server["listen"]
            and all(_loopback(address) for address in server["listen"])
            for server in servers.values()
        )
    )


def _funnel_enabled(config: dict) -> bool:
    # Serve status reports background and per-session foreground config.
    flags = config.get("AllowFunnel", {})
    if not all(type(flag) is bool for flag in flags.values()):
        raise ValueError("invalid Funnel status")
    return any(flags.values()) or any(
        _funnel_enabled(child) for child in config.get("Foreground", {}).values()
    )


def _serve_host(plan: ServePlan) -> str:
    return plan.pages_origin.removeprefix("https://").rsplit(":", 1)[0]


def _matches_funnel(status: dict, plan: ServePlan | None) -> bool:
    """Funnel is exactly the plan's public mappings: none without the agent."""
    public = {
        f"{_serve_host(plan)}:{mapping.https}": True
        for mapping in (plan.mappings() if plan is not None else ())
        if mapping.funnel
    }
    enabled = _funnel_enabled(status)  # also validates every flag
    if not public:
        return not enabled
    return status.get("AllowFunnel") == public and not any(
        _funnel_enabled(child) for child in status.get("Foreground", {}).values()
    )


def _serve_groups(plan: ServePlan) -> dict[int, list[ServeMapping]]:
    """The plan's mappings by HTTPS port, in plan order."""
    groups: dict[int, list[ServeMapping]] = {}
    for mapping in plan.mappings():
        groups.setdefault(mapping.https, []).append(mapping)
    return groups


def _group_name(mappings: list[ServeMapping]) -> str:
    if all(mapping.funnel for mapping in mappings):
        return "webhooks: " + ", ".join(
            webhook_name(mapping.path) for mapping in mappings
        )
    return ", ".join(mapping.name for mapping in mappings)


def _matches_serve(
    status: dict, plan: ServePlan, https: int, mappings: list[ServeMapping]
) -> bool:
    """The port's one Serve origin has exactly these handlers: none missing or extra."""
    suffix = f":{https}"
    handlers = {mapping.path: {"Proxy": mapping.target} for mapping in mappings}
    try:
        web = {
            address: server
            for address, server in status.get("Web", {}).items()
            if address.endswith(suffix)
        }
        return status.get("TCP", {}).get(str(https)) == {"HTTPS": True} and (
            web == {_serve_host(plan) + suffix: {"Handlers": handlers}}
        )
    except AttributeError, TypeError:
        return False


def unexpected_serve(status: dict, plan: ServePlan) -> list[str]:
    """Name each Serve entry beyond the plan's HTTPS mappings, without hosts."""
    ports = {str(mapping.https) for mapping in plan.mappings()}
    offenders = [
        f"TCP {port}{' forward' if 'TCPForward' in handler else ''}"
        for port, handler in status.get("TCP", {}).items()
        if port not in ports or "TCPForward" in handler
    ]
    offenders += [
        f"Web {port}"
        for port in (address.rsplit(":", 1)[-1] for address in status.get("Web", {}))
        if port not in ports
    ]
    if status.get("Foreground"):
        offenders.append("foreground session")
    offenders += [f"Services {name}" for name in status.get("Services", {})]
    # AllowFunnel is the Funnel check's; any other key is new Serve config.
    offenders += sorted(
        key
        for key, value in status.items()
        if value and key not in {"TCP", "Web", "Foreground", "Services", "AllowFunnel"}
    )
    return offenders


def _check_agent_storage_encryption(
    data: Path,
    backup_dir: str | None,
    report: Callable[[str, bool, str, str], None],
) -> None:
    """Read-only host/backup volume encryption report and capture-gate check."""
    encryption = check_storage_encryption(data, backup_dir)
    print(
        f"agent host volume encryption: "
        f"{format_volume_encryption(encryption.host)} (informational)"
    )
    print(
        f"agent backup volume encryption: "
        f"{format_volume_encryption(encryption.backup)} (informational)"
    )
    agents_md = Path(zeta_environment(data)["ZETA_HOME"]) / "AGENTS.md"
    capture = provisioned_personal_capture_state(agents_md)
    if capture == "enabled":
        report(
            "agent personal automatic capture",
            encryption.verified,
            "enabled (host and backup volumes encrypted)",
            "enabled without verified host and backup volume encryption; run bin/nm up agent",
        )
    elif capture in ("disabled", "absent"):
        detail = (
            "disabled (host and backup volumes encrypted; run bin/nm up agent to enable)"
            if encryption.verified
            else "disabled (volume encryption not verified)"
        )
        report("agent personal automatic capture", True, detail, "")
    else:
        report(
            "agent personal automatic capture",
            False,
            "",
            "unrecognized AGENTS.md capture policy; run bin/nm up agent",
        )


def _check_agent_github_token(
    data: Path, report: Callable[[str, bool, str, str], None]
) -> None:
    """The hosted GitHub token's presence and safety, by name only: never its
    value, identity, or path. Missing is informational: code proposals stay
    off until it is set."""
    problems = agent_github.inspect(data)
    if problems is None:
        print(
            "agent github token: missing (informational; code proposals stay off "
            "until bin/nm agent-github-token)"
        )
        return
    report(
        "agent github token",
        not problems,
        "present",
        "; ".join(problems) + "; run bin/nm agent-github-token again",
    )


def _check_service_diagnostics(
    repo: Path,
    manifests: dict[str, Manifest],
    env: dict[str, str],
    report: Callable[[str, bool, str, str], None],
) -> None:
    """Run per-service read-only doctor checks for installed services."""
    if "documents" in manifests:
        for subject, good, success, failure in documents_key.doctor_checks(
            repo / service_data_dir(environ=env)
        ):
            report(subject, good, success, failure)

    if "agent" in manifests:
        # Written by the Linq subscription, which needs the Funnel first.
        secret = "present" if env.get("LINQ_WEBHOOK_SECRET") else "missing"
        print(f"agent LINQ_WEBHOOK_SECRET: {secret} (informational)")
        agent_data = repo / service_data_dir(environ=env)
        # Names only: the engine's MCP secrets are never printed.
        secrets = mcp_env_path(agent_data)
        try:
            names = sorted(mcp_env.read(secrets))
            report(
                "agent mcp.env",
                True,
                f"names: {', '.join(names)}" if names else "no secrets",
                "",
            )
        except ValueError as exc:
            report("agent mcp.env", False, "", str(exc))
        _check_agent_github_token(agent_data, report)
        _check_agent_storage_encryption(agent_data, env.get("NM_BACKUP_DIR"), report)

    if "accounts" in manifests:
        for subject, good, success, failure in accounts_cli.doctor_checks(
            repo / service_data_dir(environ=env)
        ):
            report(subject, good, success, failure)

    if "media" in manifests:
        media_doctor.run_doctor_checks(env, report)

    if "mcp" in manifests:
        # Names and catalog states only; credentials are checked by name below.
        servers = mcp_status.read(manifests["mcp"].port)
        if not servers:
            report("mcp servers", False, "", "could not read /mcp/healthz")
        for name, good, text in mcp_status.checks(servers):
            report(f"mcp server {name}", good, text, text)


def doctor(
    repo: Path,
    nm_home: Path,
    manifests: dict[str, Manifest],
    caddyfile: Path,
    job_inspector: Callable[[], Callable[[str], tuple[Path, str | None]]],
    failed_checks: list[str] | None = None,
) -> int:
    """Report names and check results only; return 1 if a check fails.

    Appends the name of each failing check to `failed_checks` when given.
    """
    failed = False

    def report(subject: str, good: bool, success: str, failure: str) -> None:
        nonlocal failed
        print(f"{subject}: {success if good else failure}")
        failed |= not good
        if not good and failed_checks is not None and subject not in failed_checks:
            failed_checks.append(subject)

    env_file = nm_home / ".env"
    try:
        mode = stat.S_IMODE(env_file.stat().st_mode)
        report(
            ".env", mode == 0o600, "mode 0600", f"unsafe mode {mode:04o}, expected 0600"
        )
    except FileNotFoundError:
        print(".env: not present")
    except OSError:
        report(".env", False, "", "could not check mode")
    try:
        file_values = read_env(env_file)
    except OSError, ValueError:
        file_values = {}
        report(".env", False, "", "could not load configuration")

    env = file_values | os.environ
    try:
        completed = latest_backup(
            service_data_dir(environ=env), env.get("NM_BACKUP_DIR")
        )
    except (OSError, ValueError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) else str(exc)
        report("backup", False, "", detail)
    else:
        age = datetime.now(UTC) - completed
        detail = f"newest complete set: {completed.isoformat()} ({age.total_seconds() / 3600:.1f}h old)"
        if age < timedelta(0):
            report("backup", False, "", f"{detail}; backup time is in the future")
        else:
            report(
                "backup",
                age <= timedelta(hours=36),
                detail,
                f"{detail}; stale (limit 36h)",
            )

    artifacts_dir = env.get("NM_ARTIFACTS_DIR")
    if artifacts_dir:
        try:
            root = (repo / Path(artifacts_dir).expanduser()).stat()
            is_directory = stat.S_ISDIR(root.st_mode)
        except OSError, ValueError, RuntimeError:
            is_directory = False
        report(
            "NM_ARTIFACTS_DIR",
            is_directory,
            "directory exists",
            "expected an existing directory",
        )
        if is_directory:
            try:
                data_device = (repo / service_data_dir(environ=env)).stat().st_dev
            except OSError, ValueError, RuntimeError:
                device = "could not compare devices"
            else:
                device = (
                    "same device" if data_device == root.st_dev else "different devices"
                )
            print(f"artifact storage: {device} (data dir and artifacts root)")

    try:
        github_status = GitHub(repo).credential_status()
    except GitHubError:
        github_status = "other"
    if github_status == "rate limited":
        # The API budget is shared with every gh user on this host; it must not block deploys.
        print("github: rate limited (warning)")
    else:
        report(
            "github",
            github_status in {"ok", "not configured"},
            github_status,
            github_status,
        )

    try:
        offenders = exposed_listeners(
            _listen_table(),
            listener_ports(manifests.values(), gateway_port(env), env).reserved,
        )
        report(
            "TCP listeners",
            not offenders,
            "no unexpected non-loopback listeners on reserved ports",
            "; ".join(offenders),
        )
    except ValueError as exc:
        report("TCP listeners", False, "", str(exc))
    except OSError, subprocess.SubprocessError:
        report("TCP listeners", False, "", "could not read listeners")

    config = {}
    try:
        config = _read_json(
            "caddy", "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"
        )
        report(
            "Caddy listeners",
            _caddy_loopback(config),
            "loopback only",
            "not loopback only",
        )
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        report("Caddy listeners", False, "", "could not verify rendered Caddyfile")

    plan = None
    try:
        plan = serve_plan(manifests, env)
    except ValueError as exc:
        report("Serve configuration", False, "", str(exc))

    if plan is not None:
        try:
            servers = config["apps"]["http"]["servers"]
            pages = servers["pages"]
            matches = pages["listen"] == [f"{LOOPBACK}:{plan.pages}"] and [
                server["listen"] for name, server in servers.items() if name != "pages"
            ] == [[f"{LOOPBACK}:{plan.gateway}"]]
        except KeyError, TypeError, AttributeError:
            matches = False
        report(
            "Caddy gateway and pages listeners",
            matches,
            "exact loopback ports",
            "missing or unexpected loopback ports",
        )
        try:
            csp = isolation_headers(*pages_origins(plan.pages_origin))[
                "Content-Security-Policy"
            ]
            pages = config["apps"]["http"]["servers"]["pages"]
            matches = all(
                routes[0]["handle"][0]["routes"][0]["handle"][0]["response"]["set"][
                    "Content-Security-Policy"
                ]
                == [csp]
                for routes in (pages["routes"], pages["errors"]["routes"])
            )
        except IndexError, KeyError, TypeError:
            matches = False
        report(
            "Caddy pages origin",
            matches,
            "matches NM_PAGES_ORIGIN",
            "unexpected origin policy",
        )

    try:
        status = _read_json(*serve_command(env, "status", "--json"))
        public = (
            ", ".join(webhook_name(path) for path, _ in plan.webhooks)
            if plan is not None
            else ""
        )
        report(
            "Serve status",
            _matches_funnel(status, plan),
            f"Funnel only on HTTPS {WEBHOOK_HTTPS} (webhooks: {public})"
            if public
            else "Funnel off",
            f"Funnel missing or not only on HTTPS {WEBHOOK_HTTPS} (webhooks: {public})"
            if public
            else "Funnel enabled",
        )
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        AttributeError,
        TypeError,
        RecursionError,
    ):
        report("Serve status", False, "", "could not verify Funnel status")
    else:
        if plan is not None:
            for https, mappings in _serve_groups(plan).items():
                report(
                    f"Serve HTTPS {https} ({_group_name(mappings)})",
                    _matches_serve(status, plan, https, mappings),
                    "exact target",
                    "missing or unexpected HTTPS origin, route, or target",
                )
            try:
                extra = unexpected_serve(status, plan)
            except AttributeError, TypeError:
                extra = ["unreadable entries"]
            report(
                "Serve entries",
                not extra,
                "expected mappings only",
                f"unexpected: {', '.join(extra)}; run bin/nm expose to restore the expected mappings",
            )

    _check_service_diagnostics(repo, manifests, env, report)

    try:
        inspect_job = job_inspector()
    except OSError, subprocess.SubprocessError, ValueError:
        report("launchd", False, "", "could not inspect GUI domain")
        return 1
    from nm_core.config import is_deploy_checkout

    if "agent" in manifests and is_deploy_checkout(repo):
        try:
            _, state = inspect_job("agent-zeta")
            report(
                "agent-zeta job", state == "running", "running", state or "not loaded"
            )
        except OSError, ValueError, subprocess.SubprocessError:
            report("agent-zeta job", False, "", "could not inspect the auxiliary job")
        engine = agent_status.read(manifests["agent"].port)
        print(f"agent imessage: {agent_status.imessage_state(engine)} (informational)")
        try:
            pin = (repo / "zeta.rev").read_text().strip()
        except OSError:
            pin = None
        for check, good in agent_status.checks(engine, pin):
            report(f"agent {check}", good, "ok", "check agent engine status")
    for name in (*manifests, "caddy"):
        try:
            path, state = inspect_job(name)
            report(f"{name} job", state is not None, "loaded", "not loaded")
            job = plistlib.loads(path.read_bytes())
            args = job["ProgramArguments"]
            if name == "caddy":
                good = isinstance(args, list) and args[1:] == [
                    "run",
                    "--config",
                    str(caddyfile),
                    "--adapter",
                    "caddyfile",
                ]
                report(
                    "Caddy launch arguments",
                    good,
                    "use checked Caddyfile",
                    "do not use checked Caddyfile",
                )
            else:
                good = args == service_args(repo, manifests[name]) and args[4:6] == [
                    "--host",
                    LOOPBACK,
                ]
                report(
                    f"{name} listener",
                    good,
                    "loopback only",
                    "unexpected launch arguments; loopback not verified",
                )
                if name != "artifacts" and not manifests[name].secrets:
                    print(f"{name}: no declared secrets")
                    continue
                settings = job.get("EnvironmentVariables", {})
                try:
                    if not isinstance(settings, dict) or not all(
                        isinstance(key, str) and isinstance(value, str)
                        for key, value in settings.items()
                    ):
                        raise ValueError("invalid plist environment")
                    load_env(repo, environ=settings)
                except OSError, ValueError, RuntimeError:
                    report(
                        f"{name} environment", False, "", "could not load configuration"
                    )
                    continue
                if name == "artifacts" and plan is not None:
                    try:
                        launched, _ = pages_origins(settings.get("NM_PAGES_ORIGIN", ""))
                    except ValueError:
                        launched = None
                    report(
                        "artifacts launch NM_PAGES_ORIGIN",
                        launched == plan.pages_origin,
                        "matches Serve origin",
                        "missing or differs from Serve origin",
                    )
                for secret in manifests[name].secrets:
                    report(
                        f"{name} secret {secret}",
                        bool(settings.get(secret)),
                        "present",
                        "missing",
                    )
        except FileNotFoundError:
            report(f"{name} launchd config", False, "", "plist not installed")
        except (
            OSError,
            ExpatError,
            OverflowError,
            RecursionError,
            subprocess.SubprocessError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            plistlib.InvalidFileException,
        ):
            report(
                f"{name} launchd config",
                False,
                "",
                "could not verify job and rendered arguments",
            )
    return int(failed)
