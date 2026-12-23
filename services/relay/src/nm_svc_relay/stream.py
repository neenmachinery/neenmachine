"""Recipient wake hints and nonblocking SSE transport."""

import asyncio
import json
from contextlib import aclosing, suppress

from anyio import CancelScope
from nm_core.db import DatabaseBusy
from starlette.concurrency import run_in_threadpool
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
        self._terminal = asyncio.Lock()

    def notify(self, recipient):
        self.loop.call_soon_threadsafe(self.set, recipient)

    def set(self, recipient):
        for wake in self.waiters.get(recipient, {}).values():
            wake.set()

    async def terminal_write(self, write, *args, **kwargs):
        async def commit_and_end():
            # No cached frame can pass between a worker's commit and waiter removal.
            async with self._terminal:
                response, ended = await run_in_threadpool(write, *args, **kwargs)
                for recipient, join_id in ended:
                    self.end(recipient, join_id)
                return response

        # If the request is cancelled, a write that commits still ends its streams.
        return await asyncio.shield(commit_and_end())

    def end(self, recipient, join_id):
        group = self.waiters.get(recipient)
        if group is not None and (wake := group.pop(join_id, None)) is not None:
            wake.set()
            if not group:
                del self.waiters[recipient]

    def close(self):
        self.closing = True
        for recipient, group in list(self.waiters.items()):
            for join_id in list(group):
                self.end(recipient, join_id)

    async def events(self, store, secret, recipient, join_id):
        if self.closing:
            return
        self.end(recipient, join_id)
        group = self.waiters.setdefault(recipient, {})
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
                    if done:
                        break
                    heartbeat = self.loop.time() + HEARTBEAT
                    if current():
                        yield ": heartbeat\n\n"
                if not current():
                    return
                try:
                    event = query.result()
                except DatabaseBusy:
                    event = None
                except RelayError:
                    return
                finally:
                    query = None
                if event is not None:
                    cursor, expiry, lease_expiry, message = event
                    async with self._terminal:
                        if not current():
                            return
                        now = store.clock()
                        if lease_expiry <= now:
                            continue  # Requery in case a concurrent renewal extended the lease.
                        after = cursor
                        if expiry <= now:
                            continue
                    # Lock release does not suspend; the next write cannot start before yield.
                    heartbeat = self.loop.time() + HEARTBEAT
                    if current():
                        if "authority_envelope" in message:
                            message["authority_envelope"] = message[
                                "authority_envelope"
                            ].decode("utf-8")
                        yield f"id: {cursor}\nevent: message\ndata: {json.dumps(message)}\n\n"
                    continue
                try:
                    await asyncio.wait_for(
                        wake.wait(), timeout=max(0, heartbeat - self.loop.time())
                    )
                except TimeoutError:
                    heartbeat = self.loop.time() + HEARTBEAT
                    if current():
                        yield ": heartbeat\n\n"
        finally:
            if group.get(join_id) is wake:
                self.end(recipient, join_id)
            if query is not None:
                # AnyIO disconnect cancellation is level-triggered; drain inside a shield.
                with CancelScope(shield=True), suppress(Exception):
                    await asyncio.shield(query)
