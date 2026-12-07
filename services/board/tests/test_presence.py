import asyncio
from dataclasses import dataclass

import pytest
from nm_svc_board import collaboration
from nm_svc_board.app import app
from nm_svc_board.model import Author, BoardError
from nm_svc_board.presence import GRACE, Presence, Watch
from test_board import AGENT, API, batch, client, create, rectangle  # noqa: F401


@dataclass
class Timer:
    deadline: float
    callback: object
    args: tuple
    cancelled: bool = False

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.callback(*self.args)


class Clock:
    def __init__(self):
        self.now = 0
        self.timers = []

    def schedule(self, delay, callback, *args):
        timer = Timer(self.now + delay, callback, args)
        self.timers.append(timer)
        return timer

    def advance(self, now):
        self.now = now
        for timer in self.timers[:]:
            if timer.deadline <= now:
                self.timers.remove(timer)
                if not timer.cancelled:
                    timer.fire()


def test_watch_only_leases_reconnect_generation_and_scoped_done():
    clock = Clock()
    presence = Presence(lambda: clock.now, clock.schedule)
    owner = Author("same", "owner", "agent")
    metadata = {"status": "working", "focus": [], "target": None}
    first, second = [
        presence.create("board", owner, metadata)["presence_id"] for _ in range(2)
    ]
    assert first != second
    watch = Watch(asyncio.Event())
    presence.attach("board", first, owner, watch)
    with pytest.raises(BoardError, match="already has"):
        presence.attach("board", first, owner, Watch(asyncio.Event()))
    clock.advance(1)
    presence.detach(first, watch)
    obsolete = clock.timers[-1]
    clock.advance(GRACE - 0.001)
    presence.update("board", second, owner, metadata | {"status": "changed"})
    clock.advance(GRACE)
    with pytest.raises(BoardError, match="presence expired") as expired:
        presence.require("board", second, owner)
    expiry = expired.value.body
    replacement = Watch(asyncio.Event())
    presence.attach("board", first, owner, replacement)
    clock.advance(GRACE + 1)
    obsolete.fire()
    presence.detach(first, watch)
    assert presence.snapshot("board")[0]["connected"]
    for registry, board, actor in (
        (presence, "other", owner),
        (presence, "board", Author("same", "stranger", "agent")),
        (Presence(lambda: clock.now, clock.schedule), "board", owner),
    ):
        with pytest.raises(BoardError) as wrong:
            registry.require(board, first, actor)
        assert wrong.value.body == expiry
    assert presence.done("board", first, owner) == presence.done("board", first, owner)
    assert replacement.done and replacement.events[-1]["kind"] == "remove"
    assert presence.snapshot("board") == []
    with pytest.raises(BoardError) as done:
        presence.require("board", first, owner)
    assert done.value.body == expiry


def test_expired_agent_routes_do_not_access_collaboration(client, monkeypatch):  # noqa: F811
    path = f"{API}/{create(client)['id']}"
    expired = client.post(
        path + "/presence", json={"status": "brief"}, headers=AGENT
    ).json()["presence_id"]
    assert (
        client.delete(path + "/presence/" + expired, headers=AGENT).status_code == 200
    )

    def forbidden(*args):
        pytest.fail("expired request reached the durable module")

    for name in ("apply", "undo", "presence_context", "watch_cursor"):
        monkeypatch.setattr(collaboration, name, forbidden)
    body = {"presence_id": expired}
    results = [
        client.post(path + "/apply", json=batch([rectangle()]) | body, headers=AGENT),
        client.post(path + "/operations/id/undo", json=body, headers=AGENT),
        client.patch(
            path + "/presence/" + expired, json={"status": "x"}, headers=AGENT
        ),
        client.get(path + f"/watch?after=0&presence_id={expired}", headers=AGENT),
    ]
    assert all(r.status_code == 404 and r.json() == results[0].json() for r in results)
    assert app.state.notifier.waiters == {}


def test_ended_presence_record_is_capped():
    clock = Clock()
    presence = Presence(lambda: clock.now, clock.schedule)
    owner = Author("same", "owner", "agent")
    for _ in range(3000):
        identifier = presence.create("board", owner, {})["presence_id"]
        presence.done("board", identifier, owner)
    assert len(presence.ended) <= 1024
    # The newest ended presence still answers done idempotently.
    assert presence.done("board", identifier, owner)["done"]


def test_slow_watch_is_closed_instead_of_buffering_forever():
    clock = Clock()
    presence = Presence(lambda: clock.now, clock.schedule)
    owner = Author("same", "owner", "agent")
    slow = presence.create("board", owner, {})["presence_id"]
    watch = Watch(asyncio.Event())
    presence.attach("board", slow, owner, watch)
    busy = presence.create("board", owner, {"focus": []})["presence_id"]
    for step in range(5000):
        presence.update("board", busy, owner, {"focus": [str(step)]})
    assert len(watch.events) <= 256
    assert watch.done and watch.wake.is_set()
