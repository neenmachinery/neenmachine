"""The Linq webhook ingress (NM-256): a verified webhook is only a wake-up.

The agent's loopback listener (`nm_core.webhook_listener`) serves exactly
`POST LINQ_WEBHOOK_PATH`. It checks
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
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import UTC, datetime, timedelta

from nm_core.db import connect, transaction
from nm_core.webhook_listener import Headers, Listener, Route
from nm_core.webhooks import LINQ_WEBHOOK_PATH

SECRET_ENV = "LINQ_WEBHOOK_SECRET"
MAX_BODY = 64 * 1024
# A repeat of one of these makes the request malformed (two signatures with one id).
SIGNATURE_HEADERS = frozenset({"webhook-id", "webhook-timestamp", "webhook-signature"})
MAX_ID, MAX_TIMESTAMP, MAX_SIGNATURE = 256, 20, 2048
TOLERANCE_SECONDS = 300
KEEP = timedelta(hours=24)
WAKE_EVENT = "message.received"
MESSAGE_FAILED = "message.failed"
REACTION_EVENT = "reaction.added"

_LOG = logging.getLogger("nm_core.agent.webhook")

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
    """The Linq route on its own listener, and its status. `handlers` maps an
    event type to a callable that takes the payload's `data` (a dict, else None)
    and returns false when it did nothing, for example while the channel is
    disabled (the webhook is still recorded)."""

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
        self._last_at = None
        self.listener = Listener(
            "linq",
            [
                Route(
                    LINQ_WEBHOOK_PATH,
                    MAX_BODY,
                    self._verify,
                    self._handle,
                    check_head=self._check_head,
                    single_headers=SIGNATURE_HEADERS,
                )
            ],
        )

    def __repr__(self):
        return "Webhooks(<redacted>)"

    def _secret(self):
        environ = os.environ if self._environ is None else self._environ
        return parse_secret(environ.get(SECRET_ENV))

    def status(self) -> dict:
        return {
            "webhook_secret": self._secret()[0],
            "webhook_listener": self.listener.state,
            "webhook_last_at": self._last_at,
            "webhook_counts": self.listener.counts(),
        }

    async def serve(self, host: str, port: int) -> asyncio.Server | None:
        """The listener, or None when the port cannot be bound: webhooks are only a
        fast path, so the poll and the web channel keep running without them."""
        return await self.listener.serve(host, port)

    def _check_head(self, headers: Headers) -> bool | str:
        """Before the body: the secret is set and the signature headers are
        present, bounded, and inside the timestamp tolerance."""
        if self._secret()[1] is None:
            return "secret_unset"
        webhook_id = headers.get("webhook-id", "")
        timestamp = headers.get("webhook-timestamp", "")
        signatures = headers.get("webhook-signature", "")
        return (
            0 < len(webhook_id) <= MAX_ID
            and 0 < len(signatures) <= MAX_SIGNATURE
            and 0 < len(timestamp) <= MAX_TIMESTAMP
            and timestamp.isascii()
            and timestamp.isdecimal()
            and abs(self._now().timestamp() - int(timestamp)) <= TOLERANCE_SECONDS
        ) or "unauthorized"

    def _verify(self, headers: Headers, body: bytes) -> bool | str:
        _, key = self._secret()
        if key is None:
            return "secret_unset"
        return verify(
            key,
            headers["webhook-id"],
            headers["webhook-timestamp"],
            headers["webhook-signature"],
            body,
        )

    async def _handle(self, headers: Headers, body: bytes) -> str:
        now = self._now()
        digest = hashlib.sha256(headers["webhook-id"].encode()).hexdigest()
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
