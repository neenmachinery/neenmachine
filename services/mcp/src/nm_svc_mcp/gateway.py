"""The gateway core: catalog rebuild, the granted tool list, and one call path."""

import asyncio
import hashlib
import json
import logging
import time
from contextlib import suppress
from dataclasses import dataclass

from httpx2 import AsyncClient

from . import credentials
from .servers import Server, expand
from .signals import Signals
from .store import ALL, Store
from .upstream import MAX_RESULT, Upstream, UpstreamError

_LOG = logging.getLogger("nm_core.mcp")
MAX_NAME = 48
PAGE = 100
# Broker unreadable at a rebuild: rebuild again after 30 s, doubling to 5 minutes.
RETRY_FIRST, RETRY_MAX = 30.0, 300.0
# Copied from the upstream definition, byte for byte, when present.
FIELDS = ("title", "description", "inputSchema", "outputSchema", "annotations")
HINTS = {
    "unknown_tool": "Use a name from tools/list.",
    "not_granted": "This client has no grant for this tool.",
    "server_unavailable": "The upstream server could not be reached; retry later.",
    "upstream_error": "The upstream server refused or failed the request.",
    "timeout": "The upstream server did not answer in time.",
    "result_too_large": "The result is over 4 MiB.",
    "credential_unavailable": "The gateway has no usable credential for this server.",
}


def exposed_name(server: str, tool: str) -> str:
    """`<server>__<tool>`, or a deterministic short form within 48 characters."""
    full = f"{server}__{tool}"
    if len(full) <= MAX_NAME:
        return full
    tag = hashlib.sha256(tool.encode("utf-8")).hexdigest()[:6]
    return f"{full[: MAX_NAME - 7]}_{tag}"


def tool_class(tool: dict) -> str:
    """The vendor's readOnlyHint, stated as a hint: `read` only when it says so."""
    annotations = tool.get("annotations")
    hint = isinstance(annotations, dict) and annotations.get("readOnlyHint") is True
    return "read" if hint else "write"


def allowed(grants: dict[str, str], server: Server, kind: str) -> bool:
    """A grant names a definition or `*`; the definition wins. It covers every
    account the definition expands into, so a connect or disconnect never changes
    what a client may call."""
    granted = grants.get(server.definition, grants.get(ALL))
    return granted == "write" or granted == kind == "read"


def log_name(server: str) -> str:
    """A server name for logs: the definition, plus a short hash tag in place of an
    account slug (the audit table keeps the full name)."""
    definition = server.split("_", 1)[0]
    if definition == server:
        return server
    return f"{definition}~{hashlib.sha256(server.encode()).hexdigest()[:4]}"


@dataclass
class Outcome:
    result: dict  # the MCP tool result
    code: str  # the audit outcome
    error: dict | None = None  # a gateway refusal, also in `result` as JSON text


def failure(code: str, server: str | None, tool: str | None, detail=None) -> Outcome:
    body = {"error": code, "server": server, "tool": tool, "hint": HINTS[code]}
    if detail:
        body["detail"] = detail
    text = [{"type": "text", "text": json.dumps(body)}]
    return Outcome({"content": text, "isError": True}, code, body)


class Gateway:
    def __init__(
        self, store: Store, definitions: dict[str, Server], invalid: dict[str, str]
    ):
        self.store = store
        self.definitions = definitions
        self.invalid = invalid
        self.http = AsyncClient(trust_env=False, follow_redirects=False, timeout=None)
        self.signals = Signals(self.http, store.clock)
        self.servers: dict[str, Server] = {}
        self.upstreams: dict[str, Upstream] = {}
        self._expand(None)
        self.refreshing = asyncio.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.broker_read = True  # False while the last broker read failed
        self.retrying: asyncio.Task | None = None

    async def close(self) -> None:
        if self.retrying:
            self.retrying.cancel()
            with suppress(asyncio.CancelledError):
                await self.retrying
        await self.signals.close()
        await self.http.aclose()

    # catalog

    def _expand(self, connections: list[dict] | None) -> None:
        """Recompute the servers from the definitions and the broker's accounts;
        an unchanged server keeps its upstream session."""
        servers = expand(self.definitions, connections, self.servers)
        self.upstreams = {
            name: self.upstreams[name]
            if self.servers.get(name) == server
            else Upstream(server, self.http)
            for name, server in servers.items()
        }
        self.servers = servers

    async def refresh(self) -> dict[str, str]:
        """Expand the broker-backed definitions, then rebuild every server's catalog;
        a failed server keeps its last good one."""
        async with self.refreshing:
            if any(s.credential for s in self.definitions.values()):
                connections = await asyncio.to_thread(credentials.connections)
                self._expand(connections)
                self.broker_read = connections is not None
                if not self.broker_read and self.retrying is None:
                    self.retrying = asyncio.create_task(self._retry())
            names = list(self.upstreams)
            states = await asyncio.gather(*(self._refresh(n) for n in names))
        return dict(zip(names, states, strict=True))

    async def _retry(self) -> None:
        """Rebuild again until the broker can be read: a broker that starts after
        the gateway must not leave its servers unexpanded until the next schedule."""
        delay = RETRY_FIRST
        try:
            while not self.broker_read:
                await asyncio.sleep(delay)
                try:
                    await self.refresh()
                except Exception as exc:  # noqa: BLE001 - keep retrying; log the type only
                    _LOG.warning("mcp catalog retry failed: %s", type(exc).__name__)
                delay = min(delay * 2, RETRY_MAX)
        finally:
            self.retrying = None

    async def _refresh(self, name: str) -> str:
        try:
            tools = await self.upstreams[name].list_tools()
            entries, seen = [], set()
            for tool in tools:
                upstream = tool.get("name") if isinstance(tool, dict) else None
                if not isinstance(upstream, str) or not upstream or upstream in seen:
                    continue
                seen.add(upstream)
                entries.append(
                    {
                        "name": exposed_name(name, upstream),
                        "upstream": upstream,
                        "class": tool_class(tool),
                        "definition": {k: tool[k] for k in FIELDS if k in tool},
                    }
                )
        except UpstreamError as exc:
            self._credential_signal(name, exc.code)
            await asyncio.to_thread(self.store.catalog_failed, name, exc.code)
            _LOG.warning("catalog failed server=%s code=%s", log_name(name), exc.code)
            return exc.code
        await asyncio.to_thread(self.store.save_catalog, name, entries)
        _LOG.info("catalog built server=%s tools=%d", log_name(name), len(entries))
        return "ready"

    def _credential_signal(self, server: str, code: str) -> None:
        # A server with no connected account is setup, not a failure: no signal.
        # `.get`: a rebuild can drop the server while a call is in flight.
        current = self.servers.get(server)
        if (
            code == "credential_unavailable"
            and current is not None
            and current.account is not None
        ):
            # The definition only (as `Server.definition`): never the account slug.
            self.signals.credential_failed(server.split("_", 1)[0])

    def states(self, catalog: dict[str, dict] | None = None) -> dict[str, dict]:
        catalog = self.store.catalog() if catalog is None else catalog
        states = {}
        for name, server in self.servers.items():
            row = catalog.get(name)
            states[name] = {
                "valid": True,
                "definition": server.definition,
                "state": "pending" if row is None else row["error"] or "ready",
                "tools": len(row["tools"]) if row else 0,
                "built_at": row and row["built_at"],
                "credential": "broker" if server.credential else "none",
            }
            if server.credential:
                states[name]["account"] = server.label
        for name in self.invalid:
            states[name] = {"valid": False, "state": "invalid", "tools": 0}
        return dict(sorted(states.items()))

    def health(self) -> dict[str, dict]:
        """Per definition, for /healthz, status, and doctor: states, counts, and the
        credential source; never an account label or an expanded server name."""
        states = self.states()
        health = {}
        for name, definition in self.definitions.items():
            members = [s for s in self.servers.values() if s.definition == name]
            codes = [states[s.name]["state"] for s in members]
            credential = definition.credential
            health[name] = {
                "state": next((c for c in codes if c != "ready"), "ready"),
                "tools": sum(states[s.name]["tools"] for s in members),
                "credential": "broker" if credential else "none",
            }
            if credential:
                health[name]["accounts"] = sum(s.account is not None for s in members)
        for name in self.invalid:
            health[name] = {"state": "invalid", "tools": 0}
        return dict(sorted(health.items()))

    def granted(
        self, grants: dict[str, str], only: str | None = None
    ) -> tuple[str, list[tuple[str, dict]]]:
        """The granted `(server, entry)` pairs in a stable order, and a version tag."""
        catalog, servers = self.store.catalog(), self.servers
        entries, versions = [], []
        for name in sorted(servers):
            row = catalog.get(name)
            if row is None or only not in (None, name):
                continue
            versions.append(f"{name}{row['version']}")
            entries += [
                (name, e)
                for e in row["tools"]
                if allowed(grants, servers[name], e["class"])
            ]
        tag = hashlib.sha256(":".join(versions).encode()).hexdigest()[:12]
        return tag, entries

    def granted_tools(self, grants: dict[str, str]) -> tuple[str, list[dict]]:
        """The granted MCP tool definitions, and a version for page cursors."""
        tag, entries = self.granted(grants)
        return tag, [{"name": e["name"], **e["definition"]} for _, e in entries]

    def listing(self, grants: dict[str, str], server: str | None) -> list[dict]:
        """The plain tool list: upstream names, class, description, input schema."""
        return [
            {
                "server": name,
                "name": entry["upstream"],
                "class": entry["class"],
                "description": entry["definition"].get("description"),
                "input_schema": entry["definition"].get("inputSchema"),
            }
            for name, entry in self.granted(grants, server)[1]
        ]

    def page(self, grants: dict[str, str], cursor) -> dict:
        tag, tools = self.granted_tools(grants)
        offset = 0
        if isinstance(cursor, str) and cursor.startswith(f"{tag}:"):
            rest = cursor[len(tag) + 1 :]
            offset = int(rest) if rest.isdigit() and int(rest) < len(tools) else 0
        result = {"tools": tools[offset : offset + PAGE]}
        if offset + PAGE < len(tools):
            result["nextCursor"] = f"{tag}:{offset + PAGE}"
        return result

    def resolve(self, server: str, key: str, value) -> tuple[Server, dict] | None:
        """The catalog entry of `server` whose `key` (`name` or `upstream`) is value."""
        found = self.servers.get(server)
        if found is None or not isinstance(value, str):
            return None
        row = self.store.catalog().get(server)
        entry = next(
            (e for e in (row["tools"] if row else ()) if e[key] == value), None
        )
        return (found, entry) if entry else None

    # calls

    async def call(self, client: dict, name, arguments) -> Outcome:
        """One MCP tools/call by exposed name `<server>__<tool>`."""
        server = name.split("__", 1)[0] if isinstance(name, str) else "?"
        return await self._call(client, server, "name", name, arguments)

    async def call_plain(self, client: dict, server: str, tool: str, arguments):
        """One plain call by server and upstream tool name."""
        return await self._call(client, server, "upstream", tool, arguments)

    async def _call(self, client: dict, server: str, key: str, tool, arguments):
        """Forward one call; always one audit row, never its content."""
        started = time.monotonic()
        size_in = len(json.dumps(arguments, separators=(",", ":")).encode())
        resolved = await asyncio.to_thread(self.resolve, server, key, tool)
        tool, kind = (tool if isinstance(tool, str) else "?"), "unknown"
        audited = tool
        if resolved is None:
            outcome = failure("unknown_tool", None, tool)
            # The audit's tool column holds tool names, as on resolved rows: an
            # exposed name whose prefix is a known server or definition loses it.
            prefix, sep, rest = tool.partition("__")
            if key == "name" and sep and rest and self._known(prefix):
                audited = rest
        else:
            found, entry = resolved
            server, tool, kind = found.name, entry["upstream"], entry["class"]
            audited = tool
            if not allowed(client["grants"], found, kind):
                outcome = failure("not_granted", server, tool)
            else:
                outcome = await self._forward(server, tool, arguments)
        size_out = len(json.dumps(outcome.result, separators=(",", ":")).encode())
        if size_out > MAX_RESULT and outcome.code == "ok":
            outcome = failure("result_too_large", server, tool)
        ms = int((time.monotonic() - started) * 1000)
        await asyncio.to_thread(
            self.store.record_call,
            client["id"],
            server[:64],
            audited[:128],
            kind,
            outcome.code,
            ms,
            size_in,
            size_out,
        )
        _LOG.info(
            "call server=%s outcome=%s ms=%d", log_name(server[:64]), outcome.code, ms
        )
        return outcome

    def _known(self, name: str) -> bool:
        return name in self.servers or name in self.definitions

    async def _forward(self, server: str, tool: str, arguments) -> Outcome:
        params = {"name": tool}
        if arguments is not None:
            params["arguments"] = arguments
        try:
            result = await self.upstreams[server].request("tools/call", params)
        except UpstreamError as exc:
            self._credential_signal(server, exc.code)
            return failure(exc.code, server, tool, exc.detail)
        except Exception as exc:  # noqa: BLE001 - any other failure is upstream_error
            # No exception text: it could hold the injected credential.
            _LOG.warning(
                "call failed server=%s type=%s", log_name(server), type(exc).__name__
            )
            return failure("upstream_error", server, tool)
        return Outcome(result, "tool_error" if result.get("isError") is True else "ok")
