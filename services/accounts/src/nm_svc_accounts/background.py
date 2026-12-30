"""Provider-side reconciles run off the request path, one at a time per provider."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

_LOG = logging.getLogger("nm_core.accounts.background")


class Coalesced:
    """`request(work)` runs `work` soon on this object's own thread. A request while
    one runs makes it run once more after (the newest work, never a queue)."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._guard = threading.Lock()
        self._pending: Callable[[], None] | None = None
        self._thread: threading.Thread | None = None

    def request(self, work: Callable[[], None]) -> None:
        with self._guard:
            self._pending = work
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._loop, name=self._name, daemon=True
                )
                self._thread.start()

    def _loop(self) -> None:
        while True:
            with self._guard:
                work, self._pending = self._pending, None
                if work is None:
                    self._thread = None
                    return
            try:
                work()
            except Exception as exc:  # noqa: BLE001 - the thread must clear its slot
                _LOG.error("%s failed: %s", self._name, type(exc).__name__)
