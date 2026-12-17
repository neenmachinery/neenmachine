"""Complete-or-error limits shared by Tasks and Activity detail reads."""

AUTHORED_BYTES = 2 * 1024**2
CONVERSATION_ITEMS = 2000
UPSTREAM_BYTES = 8 * 1024**2
# The loopback JSON encoding can use six bytes per control character.
CONTEXT_BYTES = 6 * AUTHORED_BYTES + 2 * 1024**2


class DetailTooLarge(Exception):
    pass


class DetailBudget:
    def __init__(self):
        self._bytes = 0
        self._items = 0

    def add(self, body: str | None, *, item: bool = False):
        self._bytes += len(body.encode("utf-8", errors="replace")) if body else 0
        self._items += item
        if self._bytes > AUTHORED_BYTES or self._items > CONVERSATION_ITEMS:
            raise DetailTooLarge
