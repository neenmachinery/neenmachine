"""A hardened raw loopback listener for signed public webhooks (NM-256, NM-304).

The listener serves a table of routes, one request per connection, in this
order: read the head (deadline, size cap), parse it strictly, exact path match,
method `POST`, no `Transfer-Encoding`, `Content-Length` present and at most the
route's cap, the route's head check (required headers present and bounded), read
the body (deadline), the route's `verify(headers, body)`, then the route's
`handle(headers, body)`. Only `handle` decodes the body, so nothing parses an
unverified payload. A route whose secret is not configured answers 401 to
everything (its head check or verify returns "unauthorized"); `unconfigured`
makes such a route for a path whose handling a later release adds.

Every outcome is a short constant response from OUTCOMES, counted by reason and
never logged one by one (internet noise); a response never echoes input, except
an `Answer` a route's `handle` returns after its `verify` passed (Slack's signed
`url_verification` challenge), which is bounded printable ASCII.
"""

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass

MAX_HEAD = 16 * 1024  # request line and headers together
READ_SECONDS = 5  # the head: a slow client is cut off
# The body comes over loopback from the Tailscale proxy: a capped body needs far
# less, and a short deadline keeps slow senders from holding the slots.
BODY_SECONDS = 1
LINGER_SECONDS = 1
LINGER_BYTES = 64 * 1024
CONCURRENCY = 8
MAX_UNCONFIGURED_BODY = 1024 * 1024  # the body is never read
COUNT_CAP = 2**31 - 1

_LOG = logging.getLogger("nm_core.webhook_listener")
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_PRINTABLE = re.compile(r"[\x20-\x7e\t]*")
# A repeat of one of these headers, or of a route's own `single_headers` (two
# signatures with one id), makes the request malformed (smuggling); a repeat of
# any other header keeps the first value.
_SINGLE = frozenset({"content-length", "transfer-encoding"})
_PHRASES = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    411: "Length Required",
    413: "Content Too Large",
    500: "Internal Server Error",
    503: "Service Unavailable",
}
# Each outcome: its status and constant body. The key is also the count name.
OUTCOMES = {
    "accepted": (200, "ok"),
    "answered": (200, "ok"),  # the count of `Answer` replies; the body is the answer
    "replayed": (200, "ok"),
    "ignored": (200, "ok"),
    "bad_request": (400, "bad request"),
    "unauthorized": (401, "unauthorized"),
    "not_found": (404, "not found"),
    "method": (405, "method not allowed"),
    "length_required": (411, "length required"),
    "too_large": (413, "too large"),
    "db_error": (500, "error"),
    "error": (500, "error"),  # a route returned a key not in this table
    "secret_unset": (503, "unavailable"),
    "busy": (503, "unavailable"),
    "timeout": (None, None),  # the client was too slow: close without a reply
}

Headers = Mapping[str, str]  # lower-cased names, first value of each
_ANSWER = re.compile(r"[\x21-\x7e]{1,256}")


@dataclass(frozen=True)
class Answer:
    """A 200 whose body a verified `handle` chose (for example a provider's
    challenge). Anything but 1 to 256 visible ASCII characters is a bad request."""

    text: str


@dataclass(frozen=True)
class Route:
    """One public path. `check_head` (optional) runs before the body is read,
    `verify` on the raw body before any decode; each returns True or an OUTCOMES
    key. `handle` gets the verified request and returns an OUTCOMES key; any
    other key is answered as "error". A repeat of a header in `single_headers`
    (lower-case names) is a bad request."""

    path: str
    max_body: int
    verify: Callable[[Headers, bytes], bool | str]
    handle: Callable[[Headers, bytes], Awaitable[str | Answer]]
    check_head: Callable[[Headers], bool | str] | None = None
    single_headers: frozenset[str] = frozenset()


async def _never(_headers: Headers, _body: bytes) -> str:
    return "error"  # unreachable: verify refuses first


def unconfigured(path: str) -> Route:
    """A route that answers 401 to every well-formed POST, before its body."""
    return Route(
        path,
        MAX_UNCONFIGURED_BODY,
        lambda _headers, _body: "unauthorized",
        _never,
        check_head=lambda _headers: "unauthorized",
    )


class Listener:
    """Serve `routes` on one loopback port and keep the counts by outcome."""

    def __init__(self, name: str, routes: Iterable[Route]):
        self._name = name
        self._routes = {route.path: route for route in routes}
        self._counts = Counter()
        self._slots = asyncio.Semaphore(CONCURRENCY)
        self.state = "starting"

    def __repr__(self):
        return f"Listener({self._name})"

    def counts(self) -> dict[str, int]:
        return {
            key: min(value, COUNT_CAP) for key, value in sorted(self._counts.items())
        }

    async def serve(self, host: str, port: int) -> asyncio.Server | None:
        """The server, or None when the port cannot be bound."""
        try:
            server = await asyncio.start_server(
                self._connection, host, port, limit=MAX_HEAD
            )
        except OSError as error:
            self.state = "bind_failed"
            _LOG.error(
                "%s webhook listener bind_failed errno=%s", self._name, error.errno
            )
            return None
        self.state = "listening"
        return server

    async def _connection(self, reader, writer):
        # One request per connection. A broken or slow client only ends its own.
        with suppress(Exception):
            try:
                if self._slots.locked():
                    outcome = "busy"
                else:
                    async with self._slots:
                        outcome = await self._request(reader)
                answer = None
                if isinstance(outcome, Answer):
                    valid = _ANSWER.fullmatch(outcome.text) is not None
                    answer = outcome.text if valid else None
                    outcome = "answered" if valid else "bad_request"
                if outcome not in OUTCOMES:
                    outcome = "error"
                self._counts[outcome] += 1
                status, text = OUTCOMES[outcome]
                text = answer or text
                if status is not None:
                    writer.write(_response(status, text))
                    await asyncio.wait_for(writer.drain(), READ_SECONDS)
                if outcome not in ("busy", "timeout"):
                    # Half-close and drop what the client still sends, so a reply
                    # sent before its body is not lost to a reset. Bounded.
                    writer.write_eof()
                    await asyncio.wait_for(reader.read(LINGER_BYTES), LINGER_SECONDS)
            finally:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), READ_SECONDS)

    async def _request(self, reader) -> str | Answer:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_SECONDS)
        except TimeoutError:
            return "timeout"
        except asyncio.LimitOverrunError, asyncio.IncompleteReadError:
            return "bad_request"
        request = _parse_head(head)
        if request is None:
            return "bad_request"
        method, path, headers, repeated = request
        route = self._routes.get(path)
        if route is None:
            return "not_found"
        if repeated & route.single_headers:
            return "bad_request"
        if method != "POST":
            return "method"
        if "transfer-encoding" in headers:
            return "bad_request"
        length = headers.get("content-length")
        if length is None:
            return "length_required"
        if not (length.isascii() and length.isdecimal() and len(length) <= 9):
            return "bad_request"
        if int(length) > route.max_body:
            return "too_large"
        if route.check_head is not None:
            checked = route.check_head(headers)
            if checked is not True:
                return checked or "unauthorized"
        try:
            body = await asyncio.wait_for(reader.readexactly(int(length)), BODY_SECONDS)
        except TimeoutError:
            return "timeout"
        except asyncio.IncompleteReadError:
            return "bad_request"
        verified = route.verify(headers, body)
        if verified is not True:
            return verified or "unauthorized"
        return await route.handle(headers, body)


def _parse_head(head: bytes):
    """Method, path (query dropped), lower-cased headers, and the names that
    repeat; None when malformed."""
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        return None
    lines = text[:-4].split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not _TOKEN.fullmatch(parts[0]):
        return None
    method, target, version = parts
    if version not in ("HTTP/1.1", "HTTP/1.0") or not target.startswith("/"):
        return None
    headers = {}
    repeated = set()
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not _TOKEN.fullmatch(name) or not _PRINTABLE.fullmatch(value):
            return None
        name = name.lower()
        if name in headers:
            if name in _SINGLE:
                return None
            repeated.add(name)
            continue
        headers[name] = value.strip()
    return method, target.split("?", 1)[0], headers, repeated


def _response(status: int, text: str) -> bytes:
    body = text.encode()
    head = (
        f"HTTP/1.1 {status} {_PHRASES[status]}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n"
    )
    if status == 405:
        head += "Allow: POST\r\n"
    return (head + "\r\n").encode() + body
