"""Upstream server definitions: `servers/<name>/server.toml` in this service.

A definition whose credential names a broker provider expands into one gateway
server per connected account of that provider (`expand`).
"""

import hashlib
import ipaddress
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

SERVERS = Path(__file__).resolve().parents[2] / "servers"
NAME = re.compile(r"^[a-z][a-z0-9]{1,11}$")
# A gateway server: a definition name, or `<definition>_<account slug>`.
SERVER = re.compile(r"^[a-z][a-z0-9]{1,11}(?:_[a-z0-9]{1,11})?$")
SLUG = 11
PROVIDERS = ("github", "linear", "slack", "google")
MAX_TIMEOUT = 300


@dataclass(frozen=True)
class Credential:
    """An accounts broker provider; its token goes upstream as a bearer token."""

    provider: str


@dataclass(frozen=True)
class Server:
    name: str
    url: str
    call_timeout_s: float
    credential: Credential | None
    # A broker-backed server's connection id and label; None before expansion.
    account: str | None = None
    label: str | None = None

    @property
    def definition(self) -> str:
        return self.name.split("_", 1)[0]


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
    if not isinstance(value, dict) or value.keys() != {"provider"}:
        raise ValueError('credential must be "none" or { provider }')
    if value["provider"] not in PROVIDERS:
        raise ValueError(f"credential.provider must be one of {PROVIDERS}")
    return Credential(value["provider"])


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


def _slug(label: str) -> str:
    return "".join(
        c for c in label.lower() if c in "abcdefghijklmnopqrstuvwxyz0123456789"
    )


def _slugs(accounts: list[tuple[str, str]]) -> list[str]:
    """One slug per `(id, label)`: the label slug, or, when it is empty or shared,
    its first 7 characters plus a 4-hex tag of the connection id."""
    slugs = [_slug(label)[:SLUG] for _, label in accounts]
    return [
        slug
        if slug and slugs.count(slug) == 1
        else f"{slug[: SLUG - 4]}{hashlib.sha256(ident.encode()).hexdigest()[:4]}"
        for (ident, _), slug in zip(accounts, slugs, strict=True)
    ]


def expand(
    definitions: dict[str, Server],
    connections: list[dict] | None,
    previous: dict[str, Server] | None = None,
) -> dict[str, Server]:
    """The gateway servers: one per definition, and one per connected account of a
    broker-backed definition (`<name>` for one account, else `<name>_<slug>`).

    `connections` is the broker's metadata list, or None when the broker could not
    be read: then each broker-backed definition keeps its `previous` servers. A
    broker-backed definition with no known account stays one server with no
    account, whose calls fail `credential_unavailable` without asking the broker.
    """
    result: dict[str, Server] = {}
    for name, server in sorted(definitions.items()):
        if server.credential is None:
            result[name] = server
            continue
        provider = server.credential.provider
        if connections is None:
            kept = [s for s in (previous or {}).values() if s.definition == name]
            result |= {s.name: s for s in kept} or {name: server}
            continue
        accounts = sorted(
            (c["id"], c["account"])
            for c in connections
            if c.get("provider") == provider and c.get("status") == "connected"
        )
        if len(accounts) == 1:
            ((ident, label),) = accounts
            result[name] = replace(server, account=ident, label=label)
            continue
        if not accounts:
            result[name] = server
            continue
        for (ident, label), slug in zip(accounts, _slugs(accounts), strict=True):
            server_name = f"{name}_{slug}"
            if server_name in result:  # two 4-hex tags met; never shadow a server
                continue
            result[server_name] = replace(
                server, name=server_name, account=ident, label=label
            )
    return result
