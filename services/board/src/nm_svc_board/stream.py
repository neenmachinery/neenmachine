"""Durable board-change replay with in-process wake hints."""

import asyncio
import json
from contextlib import aclosing, suppress

from anyio import CancelScope
from starlette.responses import StreamingResponse

from . import storage
from .model import BoardError

HEARTBEAT = 15


class EventStream(StreamingResponse):
    async def stream_response(self, send):
        # A disconnect can arrive in send() while the generator is suspended at yield.
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


class Notifier:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.waiters: dict[str, set[asyncio.Event]] = {}
        self.closing = False

    async def write(self, write, *args):
        async def commit_and_wake():
            result = await asyncio.to_thread(write, *args)
            self.notify(result["id"])
            return result

        # A request cancellation must not hide a write that committed in its worker.
        return await asyncio.shield(commit_and_wake())

    def notify(self, board_id: str) -> None:
        self.loop.call_soon_threadsafe(self._wake, board_id)

    def _wake(self, board_id: str) -> None:
        for wake in self.waiters.get(board_id, ()):
            wake.set()

    def close(self) -> None:
        self.closing = True
        for board_id in list(self.waiters):
            self._wake(board_id)

    async def events(self, board_id: str, after: int, initial: dict):
        if self.closing:
            return
        wake = asyncio.Event()
        self.waiters.setdefault(board_id, set()).add(wake)
        batch = initial
        query = None
        try:
            while not self.closing:
                reset = batch["reset"]
                if reset is not None:
                    yield (
                        "event: reset\ndata: "
                        + json.dumps(reset, ensure_ascii=False, separators=(",", ":"))
                        + "\n\n"
                    )
                    return
                for event in batch["events"]:
                    after = event.pop("cursor")
                    yield (
                        f"id: {after}\nevent: board\ndata: "
                        + json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                        + "\n\n"
                    )
                wake.clear()
                query = asyncio.create_task(
                    asyncio.to_thread(storage.stream_batch, board_id, after)
                )
                try:
                    batch = await asyncio.shield(query)
                except BoardError as exc:
                    if exc.code != "database_busy":
                        return
                    batch = {"reset": None, "events": []}
                if query.done():
                    query = None
                if batch["reset"] is not None or batch["events"]:
                    continue
                try:
                    await asyncio.wait_for(wake.wait(), timeout=HEARTBEAT)
                except TimeoutError:
                    if not self.closing:
                        yield ": heartbeat\n\n"
        finally:
            group = self.waiters.get(board_id)
            if group is not None:
                group.discard(wake)
                if not group:
                    del self.waiters[board_id]
            if query is not None:
                with CancelScope(shield=True), suppress(Exception):
                    await asyncio.shield(query)
