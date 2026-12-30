"""A client for one remote streamable-HTTP MCP server.

Each request is a POST that accepts a JSON or an SSE reply; an SSE reply is read
to the message with the matching id. The upstream `Mcp-Session-Id` is kept per
server and renewed when the upstream answers 404. The credential is injected per
request from `credentials.token`; nothing from the gateway's own client is sent.
"""

import asyncio
import itertools
import json
from contextlib import aclosing, suppress

from httpx2 import AsyncClient, HTTPError, TimeoutException

from . import credentials
from .servers import Server

PROTOCOL = "2025-06-18"
MAX_RESULT = 4 * 1024 * 1024
MAX_PAGES = 50
DETAIL = 300


class UpstreamError(Exception):
    """A gateway error code (design 3.1) and an optional safe detail."""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.detail = detail


class _Expired(Exception):
    pass


class _Unauthorized(Exception):
    pass


def _scrub(text, secret):
    text = str(text)[:DETAIL]
    return text.replace(secret, "[redacted]") if secret else text


class Upstream:
    def __init__(self, server: Server, http: AsyncClient):
        self.server = server
        self.http = http
        self.session: str | None = None
        self.version = PROTOCOL
        self.ready = False
        self.lock = asyncio.Lock()
        self.ids = itertools.count(1)

    async def _headers(self) -> tuple[dict[str, str], str | None]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": self.version,
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        secret = None
        credential = self.server.credential
        if credential is not None:
            try:
                secret = await asyncio.to_thread(credentials.token, self.server)
            except credentials.CredentialUnavailable:
                raise UpstreamError("credential_unavailable") from None
            headers[credential.header] = credential.template.replace("{token}", secret)
        return headers, secret

    async def _post(self, frame: dict) -> tuple[dict | None, str | None]:
        """Send one frame; after a 401 on a broker token, forget it and retry once."""
        try:
            return await self._send(frame)
        except _Unauthorized:
            if await asyncio.to_thread(credentials.forget, self.server):
                with suppress(_Unauthorized):
                    return await self._send(frame)
        raise UpstreamError("credential_unavailable", "upstream answered HTTP 401")

    async def _send(self, frame: dict) -> tuple[dict | None, str | None]:
        """Send one frame; return the reply message with its id, and the session id."""
        headers, secret = await self._headers()
        expect = frame.get("id")
        try:
            async with self.http.stream(
                "POST", self.server.url, headers=headers, content=json.dumps(frame)
            ) as response:
                status = response.status_code
                if status == 404 and self.session:
                    raise _Expired
                if status == 401 and secret:
                    raise _Unauthorized
                if status in (401, 403):
                    raise UpstreamError(
                        "credential_unavailable" if secret else "upstream_error",
                        f"upstream answered HTTP {status}",
                    )
                if status >= 400:
                    raise UpstreamError(
                        "server_unavailable" if status >= 500 else "upstream_error",
                        f"upstream answered HTTP {status}",
                    )
                session = response.headers.get("mcp-session-id")
                if expect is None:
                    return None, session
                kind = response.headers.get("content-type", "").split(";")[0].strip()
                if kind == "text/event-stream":
                    message = await _read_sse(response, expect)
                else:
                    message = await _read_json(response, expect)
        except HTTPError as exc:
            if isinstance(exc, TimeoutException):
                raise UpstreamError("timeout") from None
            raise UpstreamError("server_unavailable") from None
        if message is None:
            raise UpstreamError("upstream_error", "no reply with the request id")
        if "error" in message:
            error = message["error"]
            detail = (
                f"{error.get('code')}: {error.get('message')}"
                if isinstance(error, dict)
                else "error"
            )
            raise UpstreamError("upstream_error", _scrub(detail, secret))
        result = message.get("result")
        if not isinstance(result, dict):
            raise UpstreamError("upstream_error", "reply has no result object")
        return result, session

    async def _initialize(self) -> None:
        self.session = None
        self.version = PROTOCOL
        result, session = await self._post(
            {
                "jsonrpc": "2.0",
                "id": next(self.ids),
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "neenmachine-mcp", "version": "1"},
                },
            }
        )
        version = result.get("protocolVersion")
        if isinstance(version, str) and version.isprintable() and len(version) <= 32:
            self.version = version
        self.session = session or None
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.ready = True

    async def request(self, method: str, params: dict) -> dict:
        """One request with the server's deadline; renews the session once on 404."""
        try:
            async with asyncio.timeout(self.server.call_timeout_s):
                for attempt in range(2):
                    async with self.lock:
                        if not self.ready:
                            await self._initialize()
                        session = self.session
                    try:
                        result, _ = await self._post(
                            {
                                "jsonrpc": "2.0",
                                "id": next(self.ids),
                                "method": method,
                                "params": params,
                            }
                        )
                        return result
                    except _Expired:
                        async with self.lock:
                            if self.session == session:
                                self.ready = False
                        if attempt:
                            raise UpstreamError(
                                "server_unavailable", "session renewal failed"
                            ) from None
        except TimeoutError:
            raise UpstreamError("timeout") from None
        except _Expired:
            raise UpstreamError(
                "server_unavailable", "session renewal failed"
            ) from None
        raise AssertionError("unreachable")

    async def list_tools(self) -> list[dict]:
        """Every tool the upstream lists, draining its pagination."""
        tools, cursor = [], None
        for _ in range(MAX_PAGES):
            result = await self.request(
                "tools/list", {"cursor": cursor} if cursor else {}
            )
            page = result.get("tools")
            if not isinstance(page, list):
                raise UpstreamError("upstream_error", "tools/list has no tools array")
            tools += page
            cursor = result.get("nextCursor")
            if not cursor:
                return tools
        raise UpstreamError("upstream_error", "tools/list has too many pages")


def _match(message, expect):
    return (
        isinstance(message, dict)
        and message.get("id") == expect
        and ("result" in message or "error" in message)
    )


async def _read_json(response, expect):
    data = bytearray()
    async with aclosing(response.aiter_bytes()) as chunks:
        async for chunk in chunks:
            data += chunk
            if len(data) > MAX_RESULT:
                raise UpstreamError("result_too_large")
    try:
        message = json.loads(data)
    except ValueError:
        raise UpstreamError("upstream_error", "reply is not JSON") from None
    if isinstance(message, list):
        message = next((item for item in message if _match(item, expect)), None)
    return message if _match(message, expect) else None


def _lines(buffer: bytearray, final: bool):
    """Pop each finished SSE line as text; only CRLF, LF, and CR end a line."""
    while True:
        ends = [i for i in (buffer.find(b"\n"), buffer.find(b"\r")) if i >= 0]
        if not ends:
            break
        cut = min(ends)
        if buffer[cut] == 13 and cut + 1 == len(buffer) and not final:
            break  # a CR at a chunk end may be the first half of CRLF
        end = cut + 2 if buffer[cut : cut + 2] == b"\r\n" else cut + 1
        line = buffer[:cut].decode("utf-8", "replace")
        del buffer[:end]
        yield line
    if final:
        yield buffer.decode("utf-8", "replace")
        yield ""
        buffer.clear()


async def _read_sse(response, expect):
    """Read SSE events until the message that answers `expect`."""
    size, buffer, data = 0, bytearray(), []
    async with aclosing(response.aiter_bytes()) as chunks:
        stream = aiter(chunks)
        while True:
            chunk = await anext(stream, None)
            size += len(chunk or b"")
            if size > MAX_RESULT:
                raise UpstreamError("result_too_large")
            buffer += chunk or b""
            for line in _lines(buffer, chunk is None):
                if line.startswith("data:"):
                    data.append(line[5:].removeprefix(" "))
                elif line == "" and data:
                    try:
                        message = json.loads("\n".join(data))
                    except ValueError:
                        message = None
                    data = []
                    if _match(message, expect):
                        return message
            if chunk is None:
                return None
