"""The gateway core: catalog rebuild, the granted tool list, and one call path."""

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass

from httpx2 import AsyncClient

from .servers import Server
from .store import ALL, Store
from .upstream import MAX_RESULT, Upstream, UpstreamError

_LOG = logging.getLogger("nm_core.mcp")
MAX_NAME = 48
PAGE = 100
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


def allowed(grants: dict[str, str], server: str, kind: str) -> bool:
    granted = grants.get(server, grants.get(ALL))
    return granted == "write" or granted == kind == "read"


def failure(code: str, server: str | None, tool: str | None, detail=None) -> dict:
    body = {"error": code, "server": server, "tool": tool, "hint": HINTS[code]}
    if detail:
        body["detail"] = detail
    return {"content": [{"type": "text", "text": json.dumps(body)}], "isError": True}


@dataclass
class Outcome:
    result: dict
    code: str


class Gateway:
    def __init__(
        self, store: Store, servers: dict[str, Server], invalid: dict[str, str]
    ):
        self.store = store
        self.servers = servers
        self.invalid = invalid
        self.http = AsyncClient(trust_env=False, follow_redirects=False, timeout=None)
        self.upstreams = {name: Upstream(s, self.http) for name, s in servers.items()}
        self.refreshing = asyncio.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None

    async def close(self) -> None:
        await self.http.aclose()

    # catalog

    async def refresh(self) -> dict[str, str]:
        """Rebuild every server's catalog; a failed server keeps its last good one."""
        async with self.refreshing:
            states = await asyncio.gather(*(self._refresh(n) for n in self.upstreams))
        return dict(zip(self.upstreams, states, strict=True))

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
            await asyncio.to_thread(self.store.catalog_failed, name, exc.code)
            _LOG.warning("catalog failed server=%s code=%s", name, exc.code)
            return exc.code
        await asyncio.to_thread(self.store.save_catalog, name, entries)
        _LOG.info("catalog built server=%s tools=%d", name, len(entries))
        return "ready"

    def states(self, catalog: dict[str, dict] | None = None) -> dict[str, dict]:
        catalog = self.store.catalog() if catalog is None else catalog
        states = {}
        for name in self.servers:
            row = catalog.get(name)
            states[name] = {
                "valid": True,
                "state": "pending" if row is None else row["error"] or "ready",
                "tools": len(row["tools"]) if row else 0,
                "built_at": row and row["built_at"],
            }
        for name in self.invalid:
            states[name] = {"valid": False, "state": "invalid", "tools": 0}
        return dict(sorted(states.items()))

    def granted_tools(self, grants: dict[str, str]) -> tuple[str, list[dict]]:
        """The granted tools in a stable order, and a version for page cursors."""
        catalog = self.store.catalog()
        tools, versions = [], []
        for name in sorted(self.servers):
            row = catalog.get(name)
            if row is None:
                continue
            versions.append(f"{name}{row['version']}")
            for entry in row["tools"]:
                if allowed(grants, name, entry["class"]):
                    tools.append({"name": entry["name"], **entry["definition"]})
        tag = hashlib.sha256(":".join(versions).encode()).hexdigest()[:12]
        return tag, tools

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

    def resolve(self, name) -> tuple[str, dict] | None:
        if not isinstance(name, str) or "__" not in name:
            return None
        server = name.split("__", 1)[0]
        if server not in self.servers:
            return None
        row = self.store.catalog().get(server)
        entry = next(
            (e for e in (row["tools"] if row else ()) if e["name"] == name), None
        )
        return (server, entry) if entry else None

    # calls

    async def call(self, client: dict, name, arguments) -> dict:
        """Forward one tools/call; always one audit row, never its content."""
        started = time.monotonic()
        size_in = len(json.dumps(arguments, separators=(",", ":")).encode())
        resolved = await asyncio.to_thread(self.resolve, name)
        server = name.split("__", 1)[0] if isinstance(name, str) else "?"
        tool, kind = (name if isinstance(name, str) else "?"), "unknown"
        if resolved is None:
            outcome = Outcome(failure("unknown_tool", None, tool), "unknown_tool")
        else:
            server, entry = resolved
            tool, kind = entry["upstream"], entry["class"]
            if not allowed(client["grants"], server, kind):
                outcome = Outcome(failure("not_granted", server, tool), "not_granted")
            else:
                outcome = await self._forward(server, tool, arguments)
        size_out = len(json.dumps(outcome.result, separators=(",", ":")).encode())
        if size_out > MAX_RESULT and outcome.code == "ok":
            outcome = Outcome(
                failure("result_too_large", server, tool), "result_too_large"
            )
        ms = int((time.monotonic() - started) * 1000)
        await asyncio.to_thread(
            self.store.record_call,
            client["id"],
            server[:64],
            tool[:128],
            kind,
            outcome.code,
            ms,
            size_in,
            size_out,
        )
        _LOG.info("call server=%s outcome=%s ms=%d", server[:64], outcome.code, ms)
        return outcome.result

    async def _forward(self, server: str, tool: str, arguments) -> Outcome:
        params = {"name": tool}
        if arguments is not None:
            params["arguments"] = arguments
        try:
            result = await self.upstreams[server].request("tools/call", params)
        except UpstreamError as exc:
            return Outcome(failure(exc.code, server, tool, exc.detail), exc.code)
        except Exception as exc:  # noqa: BLE001 - any other failure is upstream_error
            # No exception text: it could hold the injected credential.
            _LOG.warning("call failed server=%s type=%s", server, type(exc).__name__)
            return Outcome(failure("upstream_error", server, tool), "upstream_error")
        return Outcome(result, "tool_error" if result.get("isError") is True else "ok")
