"""The Linq webhook ingress (NM-256): a verified webhook is only a wake-up.

A dedicated loopback listener serves exactly `POST LINQ_WEBHOOK_PATH`. It checks
the Standard Webhooks signature, records the webhook id durably, answers 200, and
then hands the event to the handler for its `event_type` (a `message.received`
wakes the iMessage poll, a `message.failed` also the delivery check, and a
`reaction.added` also names the message it is on, a hint of which message the
poll reads from the API). It never reads a message from
the payload: the poll reads every message from the Linq API, so webhook and poll
dedupe by construction. Only `event_type` and the `data` object passed to its
handler are read from the body; an event type without a handler is acked and
ignored.

Rejections are counted by reason and never logged one by one (internet noise).
Responses are short constant strings and never echo input. The secret never
appears in a log line, an error, a response, or the status.
"""

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta

from nm_core.agent import LINQ_WEBHOOK_PATH
from nm_core.db import connect, transaction

SECRET_ENV = "LINQ_WEBHOOK_SECRET"
MAX_BODY = 64 * 1024
MAX_HEAD = 16 * 1024  # request line and headers together
MAX_ID, MAX_TIMESTAMP, MAX_SIGNATURE = 256, 20, 2048
TOLERANCE_SECONDS = 300
READ_SECONDS = 5  # the head: a slow client is cut off
# The body comes over loopback from the Tailscale proxy: 64 KiB needs far less, and
# a short deadline keeps slow senders from holding the slots.
BODY_SECONDS = 1
LINGER_SECONDS = 1
CONCURRENCY = 8
KEEP = timedelta(hours=24)
WAKE_EVENT = "message.received"
MESSAGE_FAILED = "message.failed"
REACTION_EVENT = "reaction.added"
COUNT_CAP = 2**31 - 1

_LOG = logging.getLogger("nm_core.agent.webhook")
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_PRINTABLE = re.compile(r"[\x20-\x7e\t]*")
# A repeat of one of these headers makes the request malformed (smuggling, or two
# signatures with one id); a repeat of any other header keeps the first value.
_SINGLE = frozenset(
    {
        "content-length",
        "transfer-encoding",
        "webhook-id",
        "webhook-timestamp",
        "webhook-signature",
    }
)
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
    "replayed": (200, "ok"),
    "ignored": (200, "ok"),
    "bad_request": (400, "bad request"),
    "unauthorized": (401, "unauthorized"),
    "not_found": (404, "not found"),
    "method": (405, "method not allowed"),
    "length_required": (411, "length required"),
    "too_large": (413, "too large"),
    "db_error": (500, "error"),
    "secret_unset": (503, "unavailable"),
    "busy": (503, "unavailable"),
    "timeout": (None, None),  # the client was too slow: close without a reply
}

_SCHEMA = (
    # A hash of the webhook id (a Linq event id, never a person's id); no payload.
    """CREATE TABLE IF NOT EXISTS linq_webhook_receipts (
        webhook_digest TEXT PRIMARY KEY, received_at TEXT NOT NULL
    )""",
)


def parse_secret(value: str | None) -> tuple[str, bytes | None]:
    """("set", key), ("unset", None), or ("invalid", None). Never echoes the value."""
    if not value:
        return "unset", None
    raw = value.removeprefix("whsec_")
    try:
        key = base64.b64decode(raw, validate=True)
    except binascii.Error, ValueError:
        return "invalid", None
    return ("set", key) if key else ("invalid", None)


def verify(key: bytes, webhook_id: str, timestamp: str, signatures: str, body: bytes):
    """Standard Webhooks: HMAC-SHA256 over `{id}.{timestamp}.{body}`, any `v1,` match."""
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest())
    return any(
        candidate.startswith("v1,")
        and hmac.compare_digest(expected, candidate[3:].encode())
        for candidate in signatures.split()
    )


def _record(digest: str, now: datetime) -> bool:
    """Commit the receipt; true when this webhook id is new. Prunes old rows."""
    with closing(connect("agent")) as db, transaction(db, write=True):
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute(
            "DELETE FROM linq_webhook_receipts WHERE received_at<?",
            ((now - KEEP).isoformat(),),
        )
        return bool(
            db.execute(
                "INSERT OR IGNORE INTO linq_webhook_receipts VALUES (?,?)",
                (digest, now.isoformat()),
            ).rowcount
        )


class Webhooks:
    """Decide one webhook request and keep the counts. `handlers` maps an event
    type to a callable that takes the payload's `data` (a dict, else None) and
    returns false when it did nothing, for example while the channel is disabled
    (the webhook is still recorded)."""

    def __init__(
        self,
        handlers: Mapping[str, Callable[[dict | None], bool]],
        *,
        environ: Mapping[str, str] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._handlers = dict(handlers)
        self._environ = environ
        self._now = now
        self._counts = Counter()
        self._last_at = None
        self._slots = asyncio.Semaphore(CONCURRENCY)
        self._listener = "starting"

    def __repr__(self):
        return "Webhooks(<redacted>)"

    def _secret(self):
        environ = os.environ if self._environ is None else self._environ
        return parse_secret(environ.get(SECRET_ENV))

    def status(self) -> dict:
        return {
            "webhook_secret": self._secret()[0],
            "webhook_listener": self._listener,
            "webhook_last_at": self._last_at,
            "webhook_counts": {
                key: min(value, COUNT_CAP)
                for key, value in sorted(self._counts.items())
            },
        }

    async def serve(self, host: str, port: int) -> asyncio.Server | None:
        """The listener, or None when the port cannot be bound: webhooks are only a
        fast path, so the poll and the web channel keep running without them."""
        try:
            server = await asyncio.start_server(
                self._connection, host, port, limit=MAX_HEAD
            )
        except OSError as error:
            self._listener = "bind_failed"
            _LOG.error("linq webhook listener bind_failed errno=%s", error.errno)
            return None
        self._listener = "listening"
        return server

    async def _connection(self, reader, writer):
        # One request per connection. A broken or slow client only ends its own.
        with suppress(Exception):
            try:
                if self._slots.locked():
                    outcome = "busy"
                else:
                    async with self._slots:
                        outcome = await self._handle(reader)
                self._counts[outcome] += 1
                status, text = OUTCOMES[outcome]
                if status is not None:
                    writer.write(_response(status, text))
                    await asyncio.wait_for(writer.drain(), READ_SECONDS)
                if outcome not in ("busy", "timeout"):
                    # Half-close and drop what the client still sends, so a reply
                    # sent before its body is not lost to a reset. Bounded.
                    writer.write_eof()
                    await asyncio.wait_for(reader.read(MAX_BODY), LINGER_SECONDS)
            finally:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), READ_SECONDS)

    async def _handle(self, reader) -> str:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_SECONDS)
        except TimeoutError:
            return "timeout"
        except asyncio.LimitOverrunError, asyncio.IncompleteReadError:
            return "bad_request"
        request = _parse_head(head)
        if request is None:
            return "bad_request"
        method, path, headers = request
        if path != LINQ_WEBHOOK_PATH:
            return "not_found"
        if method != "POST":
            return "method"
        if "transfer-encoding" in headers:
            return "bad_request"
        length = headers.get("content-length")
        if length is None:
            return "length_required"
        if not (length.isascii() and length.isdecimal() and len(length) <= 9):
            return "bad_request"
        if int(length) > MAX_BODY:
            return "too_large"
        _, key = self._secret()
        if key is None:
            return "secret_unset"
        webhook_id = headers.get("webhook-id", "")
        timestamp = headers.get("webhook-timestamp", "")
        signatures = headers.get("webhook-signature", "")
        now = self._now()
        if not (
            0 < len(webhook_id) <= MAX_ID
            and 0 < len(signatures) <= MAX_SIGNATURE
            and 0 < len(timestamp) <= MAX_TIMESTAMP
            and timestamp.isascii()
            and timestamp.isdecimal()
            and abs(now.timestamp() - int(timestamp)) <= TOLERANCE_SECONDS
        ):
            return "unauthorized"
        try:
            body = await asyncio.wait_for(reader.readexactly(int(length)), BODY_SECONDS)
        except TimeoutError:
            return "timeout"
        except asyncio.IncompleteReadError:
            return "bad_request"
        if not verify(key, webhook_id, timestamp, signatures, body):
            return "unauthorized"
        digest = hashlib.sha256(webhook_id.encode()).hexdigest()
        try:
            new = await asyncio.to_thread(_record, digest, now)
        except Exception:  # noqa: BLE001 - Linq retries a 500
            _LOG.error("linq webhook receipt failed")
            return "db_error"
        self._last_at = now.isoformat()
        if not new:
            return "replayed"
        event_type, data = _event(body)
        handler = self._handlers.get(event_type)
        if handler is None:
            return "ignored"
        handled = handler(data)
        # The event type is one of the handler keys: a constant, never input.
        _LOG.info(
            "linq webhook accepted event=%s handled=%s",
            event_type,
            "yes" if handled else "no",
        )
        return "accepted"


def _parse_head(head: bytes):
    """Method, path (query dropped), and lower-cased headers; None when malformed."""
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
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not _TOKEN.fullmatch(name) or not _PRINTABLE.fullmatch(value):
            return None
        name = name.lower()
        if name in headers:
            if name in _SINGLE:
                return None
            continue
        headers[name] = value.strip()
    return method, target.split("?", 1)[0], headers


def _event(body: bytes):
    """The event type and the `data` object (None when either is not as expected)."""
    try:
        value = json.loads(body)
    except ValueError, RecursionError:
        return None, None
    if not isinstance(value, dict):
        return None, None
    event_type, data = value.get("event_type"), value.get("data")
    return (
        event_type if isinstance(event_type, str) else None,
        data if isinstance(data, dict) else None,
    )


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
