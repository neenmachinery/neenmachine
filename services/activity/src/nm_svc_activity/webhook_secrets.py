"""One provider's webhook secrets for the activity listener, held in memory only.

The accounts broker answers each connection's current secret and, for 24 h after a
rotation, its previous one. They are read every REFRESH_SECONDS and soon after a
signature that matched none (a rotation or a new connection), never more often
than STALE_SECONDS. When the broker cannot answer, the last secrets stay in use.
"""

import asyncio
import hashlib
import hmac
import time
from collections.abc import Callable

from nm_core import accounts

REFRESH_SECONDS = 60.0
STALE_SECONDS = 10.0
_CLIENT = "activity"


class ProviderSecrets:
    def __init__(self, provider: str, fetch: Callable[[], list[bytes]] | None = None):
        self._fetch = fetch or (lambda: accounts.webhook_secrets(_CLIENT, provider))
        self._values: tuple[bytes, ...] | None = None  # None: never read
        self._stale = asyncio.Event()
        self._last_refresh = 0.0
        self.state = "unavailable"  # unavailable | unset | set: names only

    def __repr__(self):
        return f"ProviderSecrets({self.state})"

    def head_outcome(self) -> bool | str:
        """The listener outcome before the body: True when a secret can verify."""
        if self._values is None:
            return "secret_unset"  # 503: accounts not reachable yet; retried later
        return bool(self._values) or "unauthorized"

    def matches(self, signature: bytes, message: bytes) -> bool:
        """Whether `signature` (lower-case hex) is HMAC-SHA256 of `message` under any
        secret; every secret is compared in constant time. A miss asks for a refresh."""
        matched = False
        for secret in self._values or ():
            digest = hmac.new(secret, message, hashlib.sha256).hexdigest().encode()
            matched |= hmac.compare_digest(digest, signature)
        if not matched:
            self._stale.set()
        return matched

    def refresh(self) -> None:
        self._last_refresh = time.monotonic()
        try:
            found = tuple(self._fetch())
        except accounts.AccountsError:
            if self._values is None:
                self.state = "unavailable"
            return
        self._values = found
        self.state = "set" if found else "unset"

    async def run(self) -> None:
        while True:
            await asyncio.to_thread(self.refresh)
            self._stale.clear()
            try:
                await asyncio.wait_for(self._stale.wait(), REFRESH_SECONDS)
            except TimeoutError:
                continue
            wait = self._last_refresh + STALE_SECONDS - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
