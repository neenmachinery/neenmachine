"""Content-free activity events from the gateway (`source=mcp`).

Two kinds: `key_refused` (a revoked key, or a key no client has) and
`credential_failed` (an upstream credential that does not work). Each event names
at most a client id or a server definition: never a key, a key hash, a login, an
address, an account label, a token, or call arguments. One event per subject per
UTC hour: activity keeps one row per `external_id`, and a set here stops a looping
caller from sending activity a post per call. Posting runs as a task off the
request path; a failure is logged by its exception type only.
"""

import asyncio
import logging
import time
from datetime import UTC, datetime

from httpx2 import AsyncClient
from nm_core.manifest import LOOPBACK, discover
from nm_core.web import REPO_ROOT

_LOG = logging.getLogger("nm_core.mcp")
TIMEOUT = 3.0
TITLES = {
    "key_refused": "MCP gateway refused a key",
    "credential_failed": "MCP upstream credential failed",
}


def activity_url() -> str | None:
    """The activity ingest URL on loopback, or None without an activity service."""
    for manifest in discover(REPO_ROOT):
        if manifest.name == "activity":
            return f"http://{LOOPBACK}:{manifest.port}{manifest.route}/api/events"
    return None


class Signals:
    def __init__(self, http: AsyncClient, clock=time.time):
        self.http = http
        self.clock = clock
        self.hour = ""
        self.sent: set[tuple[str, str]] = set()
        self.tasks: set[asyncio.Task] = set()

    def key_refused(self, client_id: str | None) -> None:
        """A revoked key (its client id) or a key no client has (None)."""
        self._emit("key_refused", client_id)

    def credential_failed(self, definition: str) -> None:
        self._emit("credential_failed", definition)

    def _emit(self, kind: str, scope: str | None) -> None:
        now = datetime.fromtimestamp(self.clock(), UTC)
        hour = now.strftime("%Y-%m-%dT%H")
        if hour != self.hour:
            self.hour, self.sent = hour, set()
        subject = scope or "unknown"
        if (kind, subject) in self.sent:
            return
        self.sent.add((kind, subject))
        event = {
            "source": "mcp",
            "kind": kind,
            "title": TITLES[kind],
            "scope": scope,
            "occurred_at": now.isoformat(),
            # `/`, not `:`: activity refuses `credential_failed:<x>` as a secret.
            "external_id": f"{kind}/{subject}/{hour}",
            "extra": {},
        }
        task = asyncio.get_running_loop().create_task(self._post(event))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _post(self, event: dict) -> None:
        try:
            url = await asyncio.to_thread(activity_url)
            if url is None:
                raise LookupError("no activity service")
            response = await self.http.post(url, json=event, timeout=TIMEOUT)
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - a signal never fails a call
            _LOG.warning("activity signal skipped: %s", type(exc).__name__)

    async def close(self) -> None:
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
