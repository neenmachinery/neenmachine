"""Read-only checks of a deployment's config files and supervisor state."""

import json
import os
import plistlib
import re
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from xml.parsers.expat import ExpatError

from nm_core.config import load_env, read_env
from nm_core.github import GitHub, GitHubError
from nm_core.manifest import LOOPBACK, Manifest
from nm_core.pages import pages_origins

from .render import pages_port, service_args


def _read_json(*command: str) -> dict:
    result = subprocess.run(command, check=True, capture_output=True, timeout=10)
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def _loopback(address: str) -> bool:
    return bool(re.fullmatch(rf"{re.escape(LOOPBACK)}:[0-9]+", address))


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


def doctor(
    repo: Path,
    nm_home: Path,
    manifests: dict[str, Manifest],
    caddyfile: Path,
    default_tailscale: str,
    job_inspector: Callable[[], Callable[[str], tuple[Path, str | None]]],
) -> int:
    """Report names and check results only; return 1 if a check fails."""
    failed = False

    def report(subject: str, good: bool, success: str, failure: str) -> None:
        nonlocal failed
        print(f"{subject}: {success if good else failure}")
        failed |= not good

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
    except (OSError, ValueError):
        file_values = {}
        report(".env", False, "", "could not load configuration")

    artifacts_dir = os.environ.get(
        "NM_ARTIFACTS_DIR", file_values.get("NM_ARTIFACTS_DIR")
    )
    if artifacts_dir:
        try:
            root = (repo / Path(artifacts_dir).expanduser()).stat()
            is_directory = stat.S_ISDIR(root.st_mode)
        except (OSError, ValueError, RuntimeError):
            is_directory = False
        report(
            "NM_ARTIFACTS_DIR",
            is_directory,
            "directory exists",
            "expected an existing directory",
        )
        if is_directory:
            try:
                data_dir = os.environ.get("NM_DATA_DIR", file_values.get("NM_DATA_DIR"))
                data_device = (
                    (repo / Path(data_dir or "~/.neenmachine/data").expanduser())
                    .stat()
                    .st_dev
                )
            except (OSError, ValueError, RuntimeError):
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
    report(
        "github",
        github_status in {"ok", "not configured"},
        github_status,
        github_status,
    )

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

    if "artifacts" in manifests:
        try:
            pages_origins(
                os.environ.get(
                    "NM_PAGES_ORIGIN", file_values.get("NM_PAGES_ORIGIN", "")
                )
            )
        except ValueError:
            report(
                "NM_PAGES_ORIGIN", False, "", "expected exact https://host:10000 origin"
            )
        else:
            report("NM_PAGES_ORIGIN", True, "exact origin", "")
        try:
            admin = os.environ.get(
                "NM_CADDY_ADMIN_PORT", file_values.get("NM_CADDY_ADMIN_PORT")
            )
            gateway = os.environ.get(
                "NM_GATEWAY_PORT", file_values.get("NM_GATEWAY_PORT")
            )
            port = pages_port(
                manifests.values(),
                int(gateway or "8080"),
                None if admin == "off" else int(admin or "2019"),
                os.environ.get("NM_PAGES_PORT", file_values.get("NM_PAGES_PORT")),
            )
            servers = config["apps"]["http"]["servers"]
            matches = servers["pages"]["listen"] == [f"{LOOPBACK}:{port}"]
        except (ValueError, KeyError, TypeError):
            matches = False
        report(
            "Caddy pages listener",
            matches,
            "dedicated loopback port",
            "missing or unexpected dedicated loopback port",
        )

    try:
        tailscale = (
            os.environ.get("NM_TAILSCALE", file_values.get("NM_TAILSCALE"))
            or default_tailscale
        )
        status = _read_json(tailscale, "serve", "status", "--json")
        report(
            "Serve status", not _funnel_enabled(status), "Funnel off", "Funnel enabled"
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

    try:
        inspect_job = job_inspector()
    except (OSError, subprocess.SubprocessError, ValueError):
        report("launchd", False, "", "could not inspect GUI domain")
        return 1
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
                if not manifests[name].secrets:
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
                except (OSError, ValueError, RuntimeError):
                    report(f"{name} secrets", False, "", "could not load configuration")
                    continue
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
