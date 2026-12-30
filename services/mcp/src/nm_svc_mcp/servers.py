"""Upstream server definitions: `servers/<name>/server.toml` in this service."""

import ipaddress
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

SERVERS = Path(__file__).resolve().parents[2] / "servers"
NAME = re.compile(r"^[a-z][a-z0-9]{1,11}$")
ENV = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
HEADER = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
MAX_TIMEOUT = 300


@dataclass(frozen=True)
class Credential:
    env: str
    header: str
    template: str


@dataclass(frozen=True)
class Server:
    name: str
    url: str
    call_timeout_s: float
    credential: Credential | None


def _url(value) -> str:
    parts = urlsplit(value if isinstance(value, str) else "")
    if (
        not isinstance(value, str)
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError("url must be a string with no user info, query, or fragment")
    if parts.scheme == "https" and parts.hostname:
        return value
    # Plain HTTP only to a loopback upstream (a local server or a test double).
    try:
        loopback = ipaddress.ip_address(parts.hostname or "").is_loopback
    except ValueError:
        loopback = False
    if parts.scheme == "http" and loopback:
        return value
    raise ValueError("url must be https (http only on loopback)")


def _credential(value) -> Credential | None:
    if value == "none":
        return None
    if not isinstance(value, dict) or value.keys() != {"env", "header", "template"}:
        raise ValueError('credential must be "none" or a table: env, header, template')
    env, header, template = value["env"], value["header"], value["template"]
    if not isinstance(env, str) or not ENV.match(env):
        raise ValueError("credential.env must be an environment variable name")
    if not isinstance(header, str) or not HEADER.match(header):
        raise ValueError("credential.header must be a header name")
    if (
        not isinstance(template, str)
        or template.count("{token}") != 1
        or not template.isprintable()
        or len(template) > 64
    ):
        raise ValueError("credential.template must hold {token} once")
    return Credential(env, header, template)


def parse(name: str, data: dict) -> Server:
    if not NAME.match(name):
        raise ValueError("server name must match ^[a-z][a-z0-9]{1,11}$")
    allowed = {"transport", "url", "call_timeout_s", "credential"}
    if not data.keys() <= allowed or not {"transport", "url", "credential"} <= (
        data.keys()
    ):
        raise ValueError("keys must be transport, url, credential, call_timeout_s")
    if data["transport"] != "http":
        raise ValueError('transport must be "http"')
    timeout = data.get("call_timeout_s", 60)
    if type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"call_timeout_s must be in (0, {MAX_TIMEOUT}]")
    return Server(
        name, _url(data["url"]), float(timeout), _credential(data["credential"])
    )


def load(root: Path = SERVERS) -> tuple[dict[str, Server], dict[str, str]]:
    """Every definition under root: the valid ones, and an error per invalid one."""
    valid, invalid = {}, {}
    for path in sorted(root.glob("*/server.toml")):
        name = path.parent.name
        try:
            with path.open("rb") as file:
                valid[name] = parse(name, tomllib.load(file))
        except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
            invalid[name] = (
                str(exc) if isinstance(exc, ValueError) else "unreadable server.toml"
            )
    return valid, invalid
