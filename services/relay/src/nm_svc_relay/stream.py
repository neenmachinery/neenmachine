"""Recipient wake hints and nonblocking SSE transport."""

import asyncio
import json
from contextlib import aclosing, suppress

from anyio import CancelScope
from starlette.responses import StreamingResponse

from .store import RelayError

HEARTBEAT = 15


class EventStream(StreamingResponse):
    async def stream_response(self, send):
        # A disconnect can arrive in send(), while the generator is suspended at yield.
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


class Notifier:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.waiters = {}
        self.closing = False

    def notify(self, recipient):
        self.loop.call_soon_threadsafe(self.set, recipient)

    def set(self, recipient):
        for wake in self.waiters.get(recipient, {}).values():
            wake.set()

    def end(self, recipient, join_id):
        self.loop.call_soon_threadsafe(self._end, recipient, join_id)

    def _end(self, recipient, join_id):
        if (wake := self.waiters.get(recipient, {}).pop(join_id, None)) is not None:
            wake.set()

    def close(self):
        self.closing = True
        for recipient in self.waiters:
            self.set(recipient)

    async def events(self, store, secret, recipient, join_id):
        if self.closing:
            return
        group = self.waiters.setdefault(recipient, {})
        if (old := group.get(join_id)) is not None:
            old.set()
        wake = group[join_id] = asyncio.Event()
        after = 0
        heartbeat = self.loop.time() + HEARTBEAT
        query = None

        def current():
            return not self.closing and group.get(join_id) is wake

        try:
            while current():
                wake.clear()
                query = asyncio.create_task(
                    asyncio.to_thread(store.next_event, secret, after)
                )
                while current():
                    done, _ = await asyncio.wait(
                        {query}, timeout=max(0, heartbeat - self.loop.time())
                    )
                    if done or not current():
                        break
                    heartbeat = self.loop.time() + HEARTBEAT
                    yield ": heartbeat\n\n"
                if not current():
                    return
                try:
                    event = query.result()
                except RelayError as exc:
                    if exc.code != "busy":
                        return
                    event = None
                finally:
                    query = None
                if event is not None:
                    cursor, expiry, lease_expiry, message = event
                    now = store.clock()
                    if lease_expiry <= now:
                        continue  # Renew may have committed concurrently; recheck the lease.
                    after = cursor
                    if expiry > now:
                        frame = f"id: {after}\nevent: message\ndata: {json.dumps(message, ensure_ascii=False)}\n\n"
                        if expiry > store.clock():
                            heartbeat = self.loop.time() + HEARTBEAT
                            yield frame
                    continue
                try:
                    await asyncio.wait_for(
                        wake.wait(), timeout=max(0, heartbeat - self.loop.time())
                    )
                except TimeoutError:
                    if current():
                        heartbeat = self.loop.time() + HEARTBEAT
                        yield ": heartbeat\n\n"
        finally:
            if group.get(join_id) is wake:
                del group[join_id]
            if not group and self.waiters.get(recipient) is group:
                del self.waiters[recipient]
            if query is not None:
                # AnyIO disconnect cancellation is level-triggered; drain inside a shield.
                with CancelScope(shield=True), suppress(Exception):
                    await asyncio.shield(query)
