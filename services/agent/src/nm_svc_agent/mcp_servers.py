"""The engine's user-scope MCP servers over zeta's `mcp_management_v1` (NM-260).

Requests carry no secret: env and header values are `${NAME}` references to
the engine's private `mcp.env`, and replies hold names and counts only, never
a command, argument, URL, or value. `nm` is provisioning's server: every write
naming it is refused before the engine is asked.

Each request opens its own short controller connection: the calls are
home-level and never touch the main thread's session. A write reaches a
running session only when that session restarts (`restart.sessions`).
"""

import re
from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import urlsplit

from nm_core.agent import MCP_ENV_NAME, RESERVED_MCP_SERVER
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from .zeta_client import Client, Problem, Rejected, Unavailable

SCOPE = "user"  # the hosted home has no repository whose servers should run
NAME = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
REVISION = r"[0-9a-f]{64}"
# The whole value is one reference; a header may also be a bearer reference.
ENV_REF = rf"\$\{{{MCP_ENV_NAME}\}}"
HEADER_REF = rf"(?:Bearer )?{ENV_REF}"
# A test runs one bounded MCP connection; zeta's own deadline is 300 s.
TEST_DEADLINE = 310

Revision = Annotated[str, Field(pattern=f"^{REVISION}$")]
Text = Annotated[
    str, Field(min_length=1, max_length=1024, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Arg = Annotated[str, Field(max_length=1024, pattern=r"^[^\x00-\x1f\x7f]*$")]
EnvKey = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")]
HeaderKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")]
EnvRef = Annotated[str, Field(pattern=f"^{ENV_REF}$")]
HeaderRef = Annotated[str, Field(pattern=f"^{HEADER_REF}$")]


def reserved(name):
    return name.casefold() == RESERVED_MCP_SERVER


def check_target(name):
    """The `{name}` of an action route: a valid, unreserved server name."""
    if not re.fullmatch(NAME, name):
        raise Problem(422, "invalid", "Invalid server name.")
    if reserved(name):
        raise Problem(
            403, "reserved", "nm is the agent's own server and cannot be changed here."
        )


class Revisioned(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: Revision


class SetEnabled(Revisioned):
    enabled: StrictBool


class AddServer(Revisioned):
    name: str = Field(pattern=f"^{NAME}$")
    command: Text | None = None
    args: list[Arg] | None = Field(default=None, max_length=32)
    url: Text | None = None
    env: dict[EnvKey, EnvRef] = Field(default_factory=dict, max_length=32)
    headers: dict[HeaderKey, HeaderRef] = Field(default_factory=dict, max_length=32)
    oauth: StrictBool = False
    enabled: StrictBool = True

    @model_validator(mode="after")
    def shape(self):
        if (self.command is None) == (self.url is None):
            raise ValueError("Give a command or a URL.")
        if self.command is not None and (self.headers or self.oauth):
            raise ValueError("Headers and OAuth need an HTTP server.")
        if self.url is not None:
            if self.args is not None:
                raise ValueError("Arguments need a command.")
            try:
                url = urlsplit(self.url)
            except ValueError:
                raise ValueError("Invalid URL.") from None
            # A credential in the URL would be a literal secret: use a header.
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.query
                or url.fragment
            ):
                raise ValueError("Invalid URL.")
        return self

    def mutation(self):
        values = self.model_dump(exclude={"revision"}, exclude_none=True)
        for key in ("env", "headers"):
            if not values[key]:
                del values[key]
        return {**values, "scope": SCOPE}


def _names(value):
    if not isinstance(value, dict):
        return []
    return sorted(
        k for k in value if isinstance(k, str) and re.fullmatch(r"[\w-]{1,128}", k)
    )


def _word(value):
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[a-z][a-z-]{0,39}", value)
        else None
    )


def server(item):
    """One listing row with names and counts only (zeta's wire view is redacted)."""
    config = item.get("config") if isinstance(item.get("config"), dict) else {}
    auth = config.get("auth") if isinstance(config.get("auth"), dict) else {}
    transport = config.get("transport")
    count = item.get("tool_count")
    return {
        "name": item["name"],
        "reserved": reserved(item["name"]),
        "enabled": item.get("enabled") is True,
        "trusted": item.get("trusted") is True,
        "status": _word(item.get("status")) or "unknown",
        "auth": "unauthorized" if item.get("auth") == "unauthorized" else "none",
        "oauth": auth.get("type") == "oauth",
        "transport": transport if transport in ("stdio", "streamable-http") else None,
        "tool_count": count if type(count) is int and count >= 0 else 0,
        "env": _names(config.get("env")),
        "headers": _names(config.get("headers")),
    }


def listing(result):
    revision = result.get("revision")
    items = result.get("data", {}).get("items")
    if (
        not isinstance(revision, str)
        or not re.fullmatch(REVISION, revision)
        or not isinstance(items, list)
    ):
        raise ValueError("invalid MCP listing")
    rows = [
        server(item)
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and re.fullmatch(NAME, item["name"])
        and item.get("scope") == SCOPE
    ]
    return {"revision": revision, "servers": rows}


def test_result(result):
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    count = data.get("tool_count")
    return {
        "status": _word(data.get("status")) or "unknown",
        "tool_count": count if type(count) is int and count >= 0 else 0,
    }


def restart(result):
    report = result.get("restart") if isinstance(result.get("restart"), dict) else {}
    sessions = report.get("sessions")
    sessions = (
        [s for s in sessions if isinstance(s, str)]
        if isinstance(sessions, list)
        else []
    )
    return {"sessions": len(sessions), "complete": report.get("complete") is True}


_REFUSALS = {
    -32009: (
        409,
        "stale_revision",
        "The server list changed since it loaded. Reload it and check before you retry.",
    ),
    -32602: (422, "invalid", "The engine refused this server change."),
    -32004: (409, "busy", "The MCP configuration is busy. Try again."),
    -32005: (409, "state_unavailable", "The MCP configuration is unavailable."),
}


async def rpc(client, method, deadline=None, **params):
    """One management call; a refusal becomes a safe problem (no engine text)."""
    try:
        return await client.call(method, deadline=deadline, **params)
    except Rejected as exc:
        status, code, detail = _REFUSALS.get(
            exc.code, (503, "engine_unavailable", "The agent engine is unavailable.")
        )
        raise Problem(status, code, detail) from None


def _unavailable():
    return Problem(
        503,
        "engine_unavailable",
        "The agent engine is unavailable.",
        metadata={"retryable": True},
    )


@asynccontextmanager
async def _controller(path):
    try:
        client = await Client.connect(path)
    except Unavailable:
        raise _unavailable() from None
    try:
        try:
            await client.account_hello()
        except Rejected:
            raise _unavailable() from None
        yield client
    except Unavailable, ValueError, KeyError, TypeError, AttributeError:
        raise _unavailable() from None
    finally:
        await client.close()


async def _list(client):
    return listing(await rpc(client, "mcp_server_list", scope=SCOPE))


async def read(path):
    async with _controller(path) as client:
        return await _list(client)


async def write(path, method, revision, mutation):
    """One compare-and-set write, then the list and how many sessions restart."""
    async with _controller(path) as client:
        result = await rpc(client, method, revision=revision, mutation=mutation)
        return {**await _list(client), "restart": restart(result)}


async def run_test(path, name, revision):
    async with _controller(path) as client:
        result = await rpc(
            client,
            "mcp_server_test",
            deadline=TEST_DEADLINE,
            name=name,
            scope=SCOPE,
            revision=revision,
        )
    return test_result(result)


async def logout(path, name, revision):
    async with _controller(path) as client:
        await rpc(client, "mcp_auth_logout", name=name, scope=SCOPE, revision=revision)
        return await _list(client)
