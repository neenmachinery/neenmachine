"""`/webhooks/linear` (NM-304 S11): a verified Linear delivery wakes the Linear poll.

`Linear-Signature` is the hex HMAC-SHA256 of the raw body with a connection's
webhook secret (each workspace's current one, or its previous one for 24 h after a
rotation), compared in constant time before the body is decoded. Then the body's
`webhookTimestamp` (ms) must be within TIMESTAMP_SECONDS of now, so a captured
request cannot be replayed later. The receipt (`Linear-Delivery`, kept 7 days) makes
a provider retry a no-op. The delivery stores no event itself: it wakes the poll,
which stores the change under the ids it always uses (webhook and poll dedupe by
construction). Responses are constant; nothing is logged per request.
"""

import asyncio
import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime

from nm_core.webhook_listener import Headers, Route

from . import runner, store
from .model import utc_timestamp
from .webhook_secrets import ProviderSecrets

PATH = "/webhooks/linear"
MAX_BODY = 256 * 1024
TIMESTAMP_SECONDS = 60
HEADERS = frozenset({"linear-signature", "linear-delivery"})
_SIGNATURE = re.compile(r"[0-9a-f]{64}")
_DELIVERY = re.compile(r"[0-9A-Za-z-]{1,64}")
_LOG = logging.getLogger("nm_core.activity.webhooks")


class LinearRoute:
    def __init__(
        self,
        secrets: ProviderSecrets | None = None,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.secrets = secrets or ProviderSecrets("linear")
        self._now = now
        self.last_verified_at: str | None = None

    def __repr__(self):
        return "LinearRoute(<redacted>)"

    def route(self) -> Route:
        return Route(
            PATH,
            MAX_BODY,
            self._verify,
            self._handle,
            check_head=self._check_head,
            single_headers=HEADERS,
        )

    def status(self) -> dict:
        return {"secret": self.secrets.state, "last_verified_at": self.last_verified()}

    def last_verified(self) -> str | None:
        """The last verified delivery: this process's, else the newest kept receipt
        (a restart does not forget it)."""
        if self.last_verified_at is None:
            self.last_verified_at = store.last_receipt("linear:")
        return self.last_verified_at

    def _check_head(self, headers: Headers) -> bool | str:
        ready = self.secrets.head_outcome()
        if ready is not True:
            return ready
        return (
            bool(_SIGNATURE.fullmatch(headers.get("linear-signature", "")))
            and bool(_DELIVERY.fullmatch(headers.get("linear-delivery", "")))
        ) or "unauthorized"

    def _verify(self, headers: Headers, body: bytes) -> bool | str:
        if not self.secrets.matches(headers["linear-signature"].encode(), body):
            return "unauthorized"
        # Signed by a workspace secret: only now is the body decoded.
        try:
            stamp = json.loads(body).get("webhookTimestamp")
        except ValueError, RecursionError, AttributeError:
            return "bad_request"
        if type(stamp) is not int:
            return "unauthorized"
        age = self._now().timestamp() - stamp / 1000
        return abs(age) <= TIMESTAMP_SECONDS or "unauthorized"

    async def _handle(self, headers: Headers, _body: bytes) -> str:
        self.last_verified_at = utc_timestamp(self._now())
        delivery = f"linear:{headers['linear-delivery']}"
        try:
            new = await asyncio.to_thread(store.record_delivery, delivery, [])
        except Exception:  # noqa: BLE001 - a 500 leaves no receipt; Linear retries
            _LOG.error("linear webhook receipt failed")
            return "db_error"
        if not new:
            return "replayed"
        # The poll runs on its own thread after the reply, debounced.
        runner.wake("linear")
        return "accepted"
