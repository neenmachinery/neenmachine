"""The engine's user-scope MCP servers over zeta's `mcp_management_v1` (NM-260).

Requests carry no secret: env and header values are `${NAME}` references to
the engine's private `mcp.env`, and replies hold names and counts only, never
a command, argument, URL, or value. `nm` is provisioning's server: every write
naming it is refused before the engine is asked.

Each request opens its own short controller connection: the calls are
home-level and never touch the main thread's session. A write reaches a
running session only when that session restarts (`restart.sessions`).

The one exception is OAuth sign-in (`McpSignIn`): zeta ties an attempt to the
connection that started it, and a disconnect cancels it, so one held
connection lives from the start until the attempt ends.
"""

import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from nm_core.agent import FEATURES, MCP_AUTH_REMOTE, MCP_ENV_NAME, RESERVED_MCP_SERVER
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from pydantic_core import PydanticCustomError

from .zeta_client import Client, Problem, Rejected, Unavailable

SCOPE = "user"  # the hosted home has no repository whose servers should run
NAME = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
REVISION = r"[0-9a-f]{64}"
# The whole value is one reference; a header may also be a bearer reference.
ENV_REF = rf"\$\{{{MCP_ENV_NAME}\}}"
HEADER_REF = rf"(?:Bearer )?{ENV_REF}"
# A test runs one bounded MCP connection; zeta's own deadline is 300 s.
TEST_DEADLINE = 310

URL_FORM = "the url needs http or https and a host."
URL_SECRET = (
    "the url cannot have a query, fragment, or user name;"
    " put a token in a header reference."
)

Revision = Annotated[str, Field(pattern=f"^{REVISION}$")]
Text = Annotated[
    str, Field(min_length=1, max_length=1024, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Arg = Annotated[str, Field(max_length=1024, pattern=r"^[^\x00-\x1f\x7f]*$")]
EnvKey = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")]
HeaderKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")]
EnvRef = Annotated[str, Field(pattern=f"^{ENV_REF}$")]
HeaderRef = Annotated[str, Field(pattern=f"^{HEADER_REF}$")]


# A shape refusal the API may show as is: fixed lowercase text, never the input.
SHAPE = "mcp_shape"


def _shape(text):
    return PydanticCustomError(SHAPE, text)


def reserved(name):
    return name.casefold() == RESERVED_MCP_SERVER


def check_target(name):
    """The `{name}` of an action route: a valid, unreserved server name."""
    if not re.fullmatch(NAME, name):
        raise Problem(422, "invalid", "invalid server name.")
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
            raise _shape("give a command or a url.")
        if self.command is not None and (self.headers or self.oauth):
            raise _shape("headers and oauth need an http server.")
        if self.url is not None:
            if self.args is not None:
                raise _shape("arguments need a command.")
            try:
                url = urlsplit(self.url)
                host = url.hostname
            except ValueError:
                raise _shape(URL_FORM) from None
            if url.scheme not in ("http", "https") or not host:
                raise _shape(URL_FORM)
            # A credential in the URL would be a literal secret: use a header.
            if (
                url.username is not None
                or url.password is not None
                or url.query
                or url.fragment
            ):
                raise _shape(URL_SECRET)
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


def tested(result):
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
        "the server list changed since it loaded. reload it and check before you retry.",
    ),
    -32602: (422, "invalid", "the engine refused this server change."),
    -32004: (409, "busy", "the mcp configuration is busy. try again."),
    -32005: (409, "state_unavailable", "the mcp configuration is unavailable."),
}


async def rpc(client, method, deadline=None, **params):
    """One management call; a refusal becomes a safe problem (no engine text)."""
    try:
        return await client.call(method, deadline=deadline, **params)
    except Rejected as exc:
        status, code, detail = _REFUSALS.get(
            exc.code, (503, "engine_unavailable", "the agent engine is unavailable.")
        )
        raise Problem(status, code, detail) from None


def _unavailable():
    return Problem(
        503,
        "engine_unavailable",
        "the agent engine is unavailable.",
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
        try:
            result = await rpc(client, method, revision=revision, mutation=mutation)
        except Problem as exc:
            # zeta refuses a taken name as invalid params; say which, from the list.
            name = mutation["name"]
            if (
                method == "mcp_server_add"
                and exc.code == "invalid"
                and any(s["name"] == name for s in (await _list(client))["servers"])
            ):
                raise Problem(
                    409, "exists", f"a server named “{name}” exists."
                ) from None
            raise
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
    return tested(result)


async def logout(path, name, revision):
    async with _controller(path) as client:
        await rpc(client, "mcp_auth_logout", name=name, scope=SCOPE, revision=revision)
        return await _list(client)


# ---- OAuth sign-in from any browser on the tailnet (NM-260 M3) ----------------
#
# zeta starts a remote attempt (`mcp_auth_start` with `remote: true`) and replies
# with the provider's authorization URL; the browser signs in there and the
# provider redirects to zeta's loopback `redirect_uri`. On a phone or laptop
# that redirect lands on the client device's own loopback and fails, so the
# operator pastes the address it shows; `mcp_auth_complete` hands it to the
# attempt, and zeta checks its origin, path, state, and code. A browser on the
# host itself reaches zeta's listener and finishes without a paste.
#
# The authorization URL appears only in the direct start reply and the pasted
# address only in its own request: neither is kept, logged, echoed, or fetched.
# The attempt is owned by one held connection: complete, status, and cancel act
# only on the connection that started it (zeta keys attempts by connection), and
# its disconnect cancels the attempt (zeta `MCPAuth.close_connection`).

_AUDIT = logging.getLogger("nm_core.agent.main")

SIGN_IN_LIFE = 300  # zeta's OAUTH_LISTEN_TIMEOUT_SECONDS: the callback deadline
SIGN_IN_DEADLINE = 310  # the backstop: an abandoned attempt still ends
SIGN_IN_GRACE = 60  # a pending token exchange at the backstop may still finish
SIGN_IN_POLL = 1
START_DEADLINE = 60  # discovery and registration: up to four 10 s requests
MAX_AUTHORIZATION_URL = 8192
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "expired", "ended"})

START_FAILED = (
    "sign-in could not start. check the server’s url and oauth settings,"
    " then try again."
)
UNSUPPORTED = (
    "this agent engine cannot finish sign-in from the web."
    " update the agent (bin/nm up agent)."
)
NOT_PENDING = "no sign-in is pending for this server. start sign-in again."
ENDED = "this sign-in expired or ended. start sign-in again."
_CALLBACK = {
    "state_mismatch": (
        "this address is from a different sign-in. paste the one from this attempt."
    ),
    "callback_url_invalid": (
        "address not accepted: paste the address the sign-in sent your browser"
        " to. it starts with http://127.0.0.1."
    ),
}


def provider_host(url):
    """The authorization URL's host, or a fixed ValueError (never the URL)."""
    try:
        if (
            not isinstance(url, str)
            or len(url) > MAX_AUTHORIZATION_URL
            or not re.fullmatch(r"[\x21-\x7e]+", url)
        ):
            raise ValueError
        parts = urlsplit(url)
        host = parts.hostname
        if (
            not host
            or not (
                parts.scheme == "https" or (parts.scheme == "http" and host in LOOPBACK)
            )
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
        ):
            raise ValueError
        redirect = parse_qs(parts.query).get("redirect_uri", [])
        if len(redirect) != 1:
            raise ValueError
        target = urlsplit(redirect[0])
        if target.scheme != "http" or target.hostname != "127.0.0.1" or not target.port:
            raise ValueError
    except ValueError:
        raise ValueError("invalid authorization url") from None
    return host


def _state(result):
    data = result.get("data") if isinstance(result, dict) else None
    state = data.get("state") if isinstance(data, dict) else None
    return state if isinstance(state, str) else None


class McpSignIn:
    """One OAuth sign-in at a time on one held engine connection.

    `starting` and `pending` name the attempt; a terminal outcome (succeeded,
    failed, cancelled, expired, or ended) is kept, name and state only, until
    the next start. The connection closes at every terminal outcome.
    """

    def __init__(self, path, *, connect=Client.connect, clock=time.monotonic):
        self._path = path
        self._connect = connect
        self._clock = clock
        self._lock = asyncio.Lock()
        self._name = None
        self._phase = None  # "starting" or "pending" while an attempt lives
        self._client = None
        self._started = 0.0
        self._submitted = False
        self._generation = 0
        self._timer = None
        self._last = {"state": "idle"}

    def _busy(self):
        return Problem(
            409,
            "sign_in_pending",
            f"sign-in for “{self._name}” is pending. finish or cancel it first.",
        )

    async def start(self, name, revision):
        async with self._lock:
            if self._phase is not None:
                raise self._busy()
            self._generation += 1
            generation = self._generation
            self._name, self._phase, self._submitted = name, "starting", False
            self._last = {"state": "idle"}
        client = None
        outcome = None
        handed = False
        try:
            try:
                client = await self._connect(self._path)
                info = await client.call(
                    "hello",
                    protocol_version="1.2",
                    features=(*FEATURES, MCP_AUTH_REMOTE),
                )
                client.check_hello(info, FEATURES)
            except Unavailable, Rejected:
                raise _unavailable() from None
            # check_hello keeps only the features it knows; read the reply.
            if MCP_AUTH_REMOTE not in info["capabilities"]["features"]:
                raise Problem(409, "oauth_remote_unsupported", UNSUPPORTED)
            # zeta's deadline starts before its reply: take the time first, so
            # every zeta timeout counts as late and none counts early.
            started = self._clock()
            try:
                result = await rpc(
                    client,
                    "mcp_auth_start",
                    deadline=START_DEADLINE,
                    name=name,
                    scope=SCOPE,
                    revision=revision,
                    remote=True,
                )
            except Unavailable:
                outcome = "failed"  # the disconnect cancelled the attempt
                raise _unavailable() from None
            if _state(result) != "pending":
                outcome = "failed"
                raise Problem(409, "sign_in_failed", START_FAILED)
            url = result["data"].get("authorization_url")
            try:
                provider = provider_host(url)
            except ValueError:
                outcome = "failed"
                raise _unavailable() from None
            async with self._lock:
                self._client, self._phase = client, "pending"
                self._started = started
                self._timer = asyncio.create_task(self._backstop(generation))
            handed = True
            return {
                "name": name,
                "state": "pending",
                "provider": provider,
                "expires_in": SIGN_IN_LIFE,
                "authorization_url": url,
            }
        finally:
            if not handed:
                # Any way out but a pending attempt: the disconnect cancels it.
                if client is not None:
                    await client.close()
                async with self._lock:
                    if self._generation == generation and self._phase == "starting":
                        if outcome is None:
                            # Refused before an attempt began: nothing ended.
                            self._name = self._phase = None
                        else:
                            self._record(outcome)

    def _record(self, state):
        """End the attempt in memory (caller holds the lock and closes)."""
        _AUDIT.info("mcp sign-in name=%s outcome=%s", self._name, state)
        self._last = {"name": self._name, "state": state}
        self._name = self._phase = None
        if self._timer is not None and self._timer is not asyncio.current_task():
            self._timer.cancel()
        self._timer = None

    async def _end(self, state):
        client, self._client = self._client, None
        self._record(state)
        if client is not None:
            await client.close()

    def _outcome(self, state):
        if state == "pending":
            return None
        if state == "failed":
            # zeta ends an untouched attempt itself at its deadline and reports
            # only `failed`; elapsed time without a callback of ours says why.
            late = self._clock() - self._started >= SIGN_IN_LIFE
            return "expired" if late and not self._submitted else "failed"
        if state in ("succeeded", "cancelled"):
            return state
        return "ended"  # idle: zeta no longer knows this connection's attempt

    async def _poll(self):
        """Read the attempt on its connection; end it when it is terminal.

        A lost connection ends the attempt too (zeta ends an attempt with its
        connection) and is raised, so a status read answers 503, not an
        outcome: the web shows the outage and reads the outcome on retry."""
        try:
            state = _state(await self._client.call("mcp_auth_status", name=self._name))
        except Unavailable:
            await self._end("ended")
            raise
        except Rejected:
            state = "idle"
        outcome = self._outcome(state)
        if outcome is not None:
            await self._end(outcome)
        return outcome

    def _view(self):
        if self._phase == "pending":
            return {
                "name": self._name,
                "state": "pending",
                "submitted": self._submitted,
            }
        if self._phase == "starting":
            return {"name": self._name, "state": "starting"}
        return dict(self._last)

    async def status(self):
        async with self._lock:
            if self._phase == "pending":
                try:
                    await self._poll()
                except Unavailable:
                    raise _unavailable() from None
            return self._view()

    def _owned(self, name):
        if self._phase == "starting" and self._name == name:
            raise Problem(
                409, "sign_in_starting", "sign-in is starting. try again in a moment."
            )
        if self._phase != "pending" or self._name != name:
            raise Problem(409, "sign_in_not_pending", NOT_PENDING)

    async def complete(self, name, callback_url):
        async with self._lock:
            self._owned(name)
            try:
                await self._client.call(
                    "mcp_auth_complete", name=name, callback_url=callback_url
                )
            except Rejected as exc:
                if exc.callback_reason:
                    raise Problem(
                        422, exc.callback_reason, _CALLBACK[exc.callback_reason]
                    ) from None
                if exc.code == -32602:
                    raise Problem(
                        422, "callback_url_invalid", _CALLBACK["callback_url_invalid"]
                    ) from None
                code = exc.safe_code if exc.code == -32005 else None
                if code == "mcp_auth_callback_already_submitted":
                    # The host's listener or another tab was first: keep polling.
                    self._submitted = True
                    return self._view()
                if code == "mcp_auth_expired":
                    await self._end("expired")
                    raise Problem(409, "sign_in_expired", ENDED) from None
                if code == "mcp_auth_not_pending":
                    try:
                        if await self._poll() is None:
                            await self._end("ended")
                    except Unavailable:
                        pass
                    raise Problem(409, "sign_in_ended", ENDED) from None
                raise _unavailable() from None
            except Unavailable:
                await self._end("ended")
                raise _unavailable() from None
            self._submitted = True
            return self._view()

    async def cancel(self, name):
        async with self._lock:
            self._owned(name)
            try:
                # A credential commit already running may still win.
                state = _state(
                    await self._client.call("mcp_auth_cancel", name=self._name)
                )
            except Unavailable, Rejected:
                state = "cancelled"
            await self._end("succeeded" if state == "succeeded" else "cancelled")
            return self._view()

    async def _backstop(self, generation):
        """End an attempt nobody finished: zeta's own deadline plus a grace."""
        await asyncio.sleep(SIGN_IN_DEADLINE)
        waited = 0
        while True:
            async with self._lock:
                if self._generation != generation or self._phase != "pending":
                    return
                try:
                    if await self._poll() is not None:
                        return
                except Unavailable:
                    return
                if waited >= SIGN_IN_GRACE:
                    # Still pending: a token exchange that never ended.
                    try:
                        await self._client.call("mcp_auth_cancel", name=self._name)
                    except Unavailable, Rejected:
                        pass
                    await self._end("expired")
                    return
            await asyncio.sleep(SIGN_IN_POLL)
            waited += SIGN_IN_POLL

    async def aclose(self):
        async with self._lock:
            if self._phase == "pending":
                await self._end("ended")
