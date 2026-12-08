"""One board-scoped stream: durable replay plus ordered in-process presence."""

import asyncio
import json
from contextlib import aclosing

from anyio import create_task_group
from nm_core.db import DatabaseBusy
from starlette.responses import StreamingResponse

from . import collaboration
from .model import BoardError
from .presence import Watch

HEARTBEAT = 15


def _frame(event, data, cursor=None):
    identifier = f"id: {cursor}\n" if cursor is not None else ""
    return (
        f"{identifier}event: {event}\ndata: "
        + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        + "\n\n"
    )


def _error_frame(exc):
    return _frame("error", {"status": exc.status, **exc.body})


class EventStream(StreamingResponse):
    def __init__(self, events, release):
        super().__init__(events, media_type="text/event-stream")
        self.release = release

    async def __call__(self, scope, receive, send):
        # Observe disconnect even when the socket is idle between frames.
        try:
            async with aclosing(self.body_iterator), create_task_group() as tasks:

                async def send_events():
                    try:
                        await self.stream_response(send)
                    except OSError:
                        pass
                    finally:
                        tasks.cancel_scope.cancel()

                tasks.start_soon(send_events)
                await self.listen_for_disconnect(receive)
                tasks.cancel_scope.cancel()
        finally:
            self.release()


class Notifier:
    def __init__(self, presence):
        self.presence = presence
        self.loop = asyncio.get_running_loop()
        self.waiters: dict[str, set[Watch]] = {}
        self.closing = False

    async def write(self, board_id, write, *args):
        async def commit_and_wake():
            result = await asyncio.to_thread(write, *args)
            self._wake(board_id)
            return result

        # A request cancellation must not hide a write that committed in its worker.
        return await asyncio.shield(commit_and_wake())

    async def rename(self, board_id, title, author):
        async def commit_and_announce():
            board = await asyncio.to_thread(
                collaboration.rename, board_id, title, author
            )
            self._wake(board_id, board["title"])
            return board

        return await asyncio.shield(commit_and_announce())

    def _wake(self, board_id, title=None):
        for watch in self.waiters.get(board_id, ()):
            if title is not None:
                watch.title = title
            watch.wake.set()

    def close(self):
        self.closing = True
        for board_id in self.waiters:
            self._wake(board_id)

    def connect(self, board_id, identifier, author, after, current, title):
        watch = Watch(asyncio.Event())
        # No await between attach, registration, and snapshot on the single event loop.
        self.presence.attach(board_id, identifier, author, watch)
        group = self.waiters.setdefault(board_id, set())
        group.add(watch)

        def release():
            group.discard(watch)
            if not group:
                self.waiters.pop(board_id, None)
            self.presence.detach(identifier, watch)

        try:
            # shortcut: a rename that commits between watch_cursor and this attach reaches
            # this watch only on its next connect; close it if renames become frequent.
            initial = {
                "cursor": current,
                "title": title,
                "presence": self.presence.snapshot(board_id),
            }
            return EventStream(self._events(board_id, after, watch, initial), release)
        except BaseException:
            release()
            raise

    async def _replay_batch(self, board_id, after, watch):
        if watch.done:
            return []
        try:
            return await asyncio.to_thread(
                collaboration.operations_after, board_id, after, 50
            )
        except DatabaseBusy:
            return []

    def _delta_frames(self, batch, watch):
        for fact in batch:
            if self._watch_ended(watch):
                return
            cursor = fact["cursor"]
            delta = collaboration.delta(fact)
            delta["created_ids"] = [
                identifier
                for identifier, element in fact["forward"]["elements"].items()
                if element is not None and fact["revisions"][identifier] == 1
            ]
            yield cursor, _frame("delta", delta, cursor)

    def _presence_frames(self, watch):
        while watch.events:
            yield _frame("presence", watch.events.popleft())

    def _watch_ended(self, watch):
        return watch.done or self.closing

    async def _wait_for_heartbeat(self, watch, heartbeat_at):
        try:
            await asyncio.wait_for(
                watch.wake.wait(), max(0, heartbeat_at - self.loop.time())
            )
        except TimeoutError:
            return not self._watch_ended(watch)
        return False

    async def _events(self, board_id, after, watch, initial):
        yield _frame("snapshot", initial)
        heartbeat_at = self.loop.time() + HEARTBEAT
        while not self.closing:
            watch.wake.clear()
            try:
                batch = await self._replay_batch(board_id, after, watch)
            except BoardError as exc:
                yield _error_frame(exc)
                return
            for cursor, delta in self._delta_frames(batch, watch):
                after = cursor
                yield delta
            if watch.error is not None:
                yield _error_frame(watch.error)
                return
            for presence in self._presence_frames(watch):
                yield presence
            if watch.title is not None:
                title, watch.title = watch.title, None
                yield _frame("title", {"title": title})
            if self._watch_ended(watch):
                return
            if heartbeat_at - self.loop.time() <= 0:
                yield ": heartbeat\n\n"
                heartbeat_at = self.loop.time() + HEARTBEAT
            if not batch and await self._wait_for_heartbeat(watch, heartbeat_at):
                yield ": heartbeat\n\n"
                heartbeat_at = self.loop.time() + HEARTBEAT
