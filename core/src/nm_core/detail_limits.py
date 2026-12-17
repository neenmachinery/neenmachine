"""Complete-or-error limits shared by Tasks and Activity detail reads."""

from time import monotonic

DETAIL_SECONDS = 30
AUTHORED_BYTES = 2 * 1024**2
CONVERSATION_ITEMS = 2000
UPSTREAM_BYTES = 8 * 1024**2
# The loopback JSON encoding can use six bytes per control character.
CONTEXT_BYTES = 6 * AUTHORED_BYTES + 2 * 1024**2


class DetailTooLarge(Exception):
    pass


class DetailTimedOut(Exception):
    pass


class DetailDeadline:
    """One monotonic deadline across all reads of a detail, optionally shortened by warm."""

    def __init__(self, *, stop_at: float | None = None):
        end = monotonic() + DETAIL_SECONDS
        self._end = min(end, stop_at) if stop_at is not None else end

    def remaining(self) -> float:
        seconds = self._end - monotonic()
        if seconds <= 0:
            raise DetailTimedOut
        return seconds


class DetailBudget:
    def __init__(self):
        self._bytes = 0
        self._items = 0

    def add(self, body: str | None, *, item: bool = False):
        self._bytes += len(body.encode("utf-8", errors="replace")) if body else 0
        self._items += item
        if self._bytes > AUTHORED_BYTES or self._items > CONVERSATION_ITEMS:
            raise DetailTooLarge
