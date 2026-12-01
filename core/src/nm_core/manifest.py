"""The service manifest interface for services, the gateway, and the platform CLI."""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from ._validation import service_route, service_slug
from .cron import parse_cron

LOOPBACK = "127.0.0.1"
_SECRET_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TARGET = re.compile(r"(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*:[A-Za-z_]\w*", re.ASCII)


@dataclass(frozen=True, slots=True)
class Schedule:
    """A named local-time cron job targeting a synchronous, zero-argument module function."""

    name: str
    cron: str
    target: str


@dataclass(frozen=True, slots=True)
class Manifest:
    """Validated service metadata, with a fixed IPv4 loopback bind host."""

    name: str
    route: str
    port: int
    directory: Path
    public: bool = False
    schedule: tuple[Schedule, ...] = ()
    run_retention: int = 100
    secrets: tuple[str, ...] = ()
    host: Literal["127.0.0.1"] = field(default=LOOPBACK, init=False)


class ManifestError(ValueError):
    """An unreadable, invalid, or conflicting service manifest."""


def _schedules(entries: object) -> tuple[Schedule, ...]:
    if not isinstance(entries, list):
        raise TypeError("schedule must be an array of tables")
    schedules = {}
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or entry.keys() != {"name", "cron", "target"}:
            raise ValueError(f"schedule entry {index} requires name, cron, and target")
        name, cron, target = entry["name"], entry["cron"], entry["target"]
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"schedule entry {index} requires a non-blank name")
        if name in schedules:
            raise ValueError(f"duplicate schedule name {name!r}")
        if not isinstance(target, str) or not _TARGET.fullmatch(target):
            raise ValueError(f"schedule entry {index} target must be 'module:function'")
        try:
            if not isinstance(cron, str):
                raise TypeError("cron must be a string")
            parse_cron(cron)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"schedule entry {index}: {exc}") from None
        schedules[name] = Schedule(name, cron, target)
    return tuple(schedules.values())


def load_manifest(path: Path) -> Manifest:
    """Load one service.toml, or raise ManifestError with its path and the problem.

    Top-level keys: name, route, port, optional host (loopback only), public
    (default False), schedule (default empty), run_retention (default 100), and secrets (default empty).
    Unknown keys are errors.
    This validates target syntax only; it does not import service code.
    """
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ManifestError(f"{path}: cannot read manifest as UTF-8 TOML") from None

    try:
        unknown = data.keys() - {
            "name",
            "route",
            "port",
            "host",
            "public",
            "schedule",
            "run_retention",
            "secrets",
        }
        if unknown:
            raise ValueError(f"unknown manifest keys: {', '.join(sorted(unknown))}")
        name = service_slug(data.get("name"))
        route = data.get("route")
        if route != "/" or name != "dashboard":
            route = service_route(route)
        port = data.get("port")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("port must be an integer between 1 and 65535")
        if data.get("host", LOOPBACK) != LOOPBACK:
            raise ValueError(f"host must be {LOOPBACK}")
        public = data.get("public", False)
        if not isinstance(public, bool):
            raise TypeError("public must be a boolean")
        run_retention = data.get("run_retention", 100)
        if type(run_retention) is not int or run_retention < 1:
            raise ValueError("run_retention must be a positive integer")
        secrets = data.get("secrets", [])
        if (
            not isinstance(secrets, list)
            or not all(
                isinstance(name, str) and _SECRET_NAME.fullmatch(name)
                for name in secrets
            )
            or len(set(secrets)) != len(secrets)
        ):
            raise ValueError(
                "secrets must be an array of unique environment variable names"
            )
        return Manifest(
            name,
            route,
            port,
            path.parent,
            public,
            _schedules(data.get("schedule", [])),
            run_retention,
            tuple(secrets),
        )
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"{path}: {exc}") from None


def discover(repo_root: Path) -> list[Manifest]:
    """Load services/*/service.toml in path order; return [] if there are none.

    Invalid manifests, name/directory mismatches, or duplicates raise ManifestError.
    Duplicate errors identify the conflicting value and both manifest paths.
    """
    manifests = []
    seen = {}
    for path in sorted(repo_root.glob("services/*/service.toml")):
        manifest = load_manifest(path)
        if path.parent.name != manifest.name:
            raise ManifestError(
                f"{path}: name {manifest.name!r} does not match directory {path.parent.name!r}"
            )
        for field_name in ("name", "route", "port"):
            value = getattr(manifest, field_name)
            key = field_name, value
            if key in seen:
                raise ManifestError(
                    f"{path}: duplicate {field_name} {value!r} (also in {seen[key]})"
                )
            seen[key] = path
        manifests.append(manifest)
    return manifests
