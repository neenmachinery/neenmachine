"""iMessage tapbacks both ways (NM-257 A1, A2): reply.react out, the sender's
tapbacks on our texts in."""

import asyncio
import json
import logging

import pytest
from nm_svc_agent import tapback
from nm_svc_agent.imessage import RETRIES, IMessageAdapter
from nm_svc_agent.registry import RegistryError
from nm_svc_agent.steps import Call
from test_native_agent_imessage import (
    CHAT,
    ENABLED_AT,
    ENV,
    LINE,
    SECRETS,
    SENDER,
    Clock,
    FakeLinq,
    handle,
    message,
    setup,
    text_event,
    within,
)
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows
from test_native_agent_media import drain, project, runner_for_writes, running

OURS = "0a0a0a0a-1111-4222-8333-000000000001"
OTHER = "+15555550111"
QUESTION = "SENTINEL-QUESTION want me to merge the branch now? " + "x" * 80


class TapLinq(FakeLinq):
    """FakeLinq plus one message by id and the reactions endpoint."""

    def __init__(self):
        super().__init__()
        self.reactions = []  # (message id, body) of each reaction POST
        self.reads = []  # message ids read by id
        self.read_fail = []  # queued (status, payload) answers for reads by id

    def ours(self, id, text, at, reactions=()):
        record = message(
            id=id,
            created_at=at.isoformat().replace("+00:00", "Z"),
            is_from_me=True,
            from_handle=handle(LINE, True),
            parts=[{"type": "text", "value": text, "reactions": list(reactions)}],
        )
        self.messages[CHAT].append(record)
        return record

    def record(self, id):
        return next(r for r in self.messages[CHAT] if r["id"] == id)

    def __call__(self, method, target, body, headers, deadline=None):
        path = target.split("?")[0].removeprefix("/api/partner/v3")
        if path.startswith("/messages/"):
            id = path.split("/")[2]
            if method == "POST" and path.endswith("/reactions"):
                self.reactions.append((id, json.loads(body)))
                answer = {"message": "Reaction processed", "status": "accepted"}
                return 200, {}, json.dumps(answer).encode()
            if id in self.ids.values():  # a sent text: its delivery status GET
                return super().__call__(method, target, body, headers, deadline)
            self.reads.append(id)
            if self.read_fail:
                status, payload = self.read_fail.pop(0)
                return status, {}, json.dumps(payload).encode()
            return 200, {}, json.dumps(self.record(id)).encode()
        return super().__call__(method, target, body, headers, deadline)


def reaction(who, type, *, is_me=False, **extra):
    return {
        "id": "9f8b1c2d-3e4f-5061-7283-94a5b6c7d8e9",
        "handle": handle(who, is_me),
        "is_me": is_me,
        "type": type,
        "custom_emoji": None,
    } | extra


def react_call(n, replies_before, value):
    result = {"content": json.dumps({"ok": True, "receipt": value})}
    arguments = {"action": "reply.react", "params": {"reaction": "like"}}
    return Call(
        replies_before, f"react-{n}", "nm__nm_write", arguments, False, "done", result
    )


async def react(service, reaction="like"):
    return await runner_for_writes(service)._mutate(
        tapback.prepare({"reaction": reaction}), ["h"]
    )


def tap_events():
    return rows(
        "SELECT external_message_id,text,state FROM main_thread_events "
        "WHERE channel='imessage' AND external_message_id LIKE 'tapback-%' ORDER BY seq"
    )


# A1: reply.react


def test_reaction_params_are_only_the_documented_tapbacks():
    assert tapback.prepare({"reaction": "emphasize"}).params.reaction == "emphasize"
    for params in ({}, {"reaction": "heart"}, {"reaction": "like", "id": CHAT}):
        with pytest.raises(RegistryError):
            tapback.prepare(params)


def test_a_texted_react_posts_once_to_the_text_that_started_the_event(caplog):
    caplog.set_level(logging.DEBUG)

    async def check():
        clock = Clock()
        linq = TapLinq()
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        started = rows(
            "SELECT external_message_id FROM main_thread_events WHERE id=?", (event,)
        )[0]["external_message_id"]
        await running(main, event)
        value = await react(service)
        assert value == {"id": value["id"], "reaction": "like"}
        steps = (react_call(1, 1, value),)
        await project(main, event, (("r1", "before"), ("r2", "after")), steps)
        outbound = rows(
            "SELECT payload,reaction_id FROM main_thread_outbound ORDER BY seq"
        )
        assert outbound == [
            {"payload": "before", "reaction_id": None},
            {"payload": "tapback like", "reaction_id": value["id"]},
            {"payload": "after", "reaction_id": None},
        ]
        # Linq accepts the tapback, but its ack is lost, and the process restarts.
        row = rows("SELECT id FROM main_thread_outbound WHERE reaction_id IS NOT NULL")
        acks = main.ack_outbound

        async def lost(channel, id):
            return id != row[0]["id"] and await acks(channel, id)

        main.ack_outbound = lost
        await drain(adapter, clock, times=2)
        main.ack_outbound = acks
        assert linq.reactions == [(started, {"operation": "add", "type": "like"})]
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        await drain(restarted, clock)
        assert len(linq.reactions) == 1
        assert list(linq.sent.values()) == [(CHAT, "before"), (CHAT, "after")]
        assert await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM imessage_progress") == []

    asyncio.run(within(check()))
    for value in SECRETS:
        assert value not in caplog.text


def test_a_react_without_an_active_event_or_on_web_work_is_refused():
    async def check():
        clock = Clock()
        linq = TapLinq()
        main, service, adapter, _, _ = await setup(linq, clock)
        assert await react(service) == {"error": "no_active_event"}
        item = await main.enqueue(web_event("w"))
        await running(main, item.id)
        assert await react(service) == {"error": "not_texted"}
        assert rows("SELECT * FROM main_thread_reactions") == []
        audit = rows("SELECT tool,result FROM audit_events ORDER BY rowid")
        assert [a["result"] for a in audit] == [None, "failed", None, "failed"]
        assert {a["tool"] for a in audit} == {"reply.react"}
        await drain(adapter, clock)
        assert linq.reactions == []

    asyncio.run(within(check()))


def test_a_react_only_turn_needs_no_failure_text():
    async def check():
        clock = Clock()
        linq = TapLinq()
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        value = await react(service, "love")
        await project(main, event, (), (react_call(1, 0, value),))
        state = rows("SELECT state FROM main_thread_events WHERE id=?", (event,))
        assert state == [{"state": "completed"}]
        await drain(adapter, clock)
        assert [body["type"] for _, body in linq.reactions] == ["love"]
        assert linq.sent == {}

    asyncio.run(within(check()))


# A2: the sender's tapbacks in


def test_a_tapback_on_our_text_is_one_event_with_the_quoted_snippet(caplog):
    caplog.set_level(logging.DEBUG)

    async def check():
        clock = Clock()
        linq = TapLinq()
        _main, _service, adapter, _, _ = await setup(linq, clock)
        clock.advance(minutes=1)
        linq.ours(
            OURS,
            QUESTION,
            clock(),
            [
                reaction(SENDER, "like"),
                reaction(OTHER, "love"),  # another handle
                reaction(LINE, "laugh", is_me=True),  # our own
                reaction(SENDER, "sticker"),  # not a tapback
            ],
        )
        henry = linq.inbound(1, "SENTINEL-HIS-OWN", at=clock())
        linq.record(henry)["parts"][0]["reactions"] = [reaction(SENDER, "love")]
        await adapter.poll()
        snippet = QUESTION[:80]
        first = tap_events()
        assert [(e["text"], e["state"]) for e in first] == [
            (f'[tapback: like on your message: "{snippet}"]', "queued")
        ]
        # Polls and a webhook hint for the same tapback make no second event.
        await adapter.poll()
        adapter._running = True
        assert adapter._reaction({"message_id": OURS})
        await adapter.poll()
        assert linq.reads == [OURS]
        assert tap_events() == first
        # It went through the sender's admission, like a text.
        assert len(rows("SELECT * FROM imessage_admission")) == 2
        # A changed tapback is new input; a removed one is ignored.
        linq.record(OURS)["parts"][0]["reactions"] = [reaction(SENDER, "dislike")]
        await adapter.poll()
        linq.record(OURS)["parts"][0]["reactions"] = []
        await adapter.poll()
        assert [e["text"].split(" on ")[0] for e in tap_events()] == [
            "[tapback: like",
            "[tapback: dislike",
        ]

    asyncio.run(within(check()))
    for value in (*SECRETS, OURS, QUESTION[:20], "SENTINEL-HIS-OWN"):
        assert value not in caplog.text


def test_a_webhook_hint_reads_a_tapback_on_an_older_text():
    async def check():
        clock = Clock()
        linq = TapLinq()
        main, service, adapter, _, _ = await setup(linq, clock)
        clock.advance(hours=5)
        # Sent before this enable, and long outside the poll window.
        linq.ours(OURS, "done", ENABLED_AT.replace(hour=1), [reaction(SENDER, "love")])
        await adapter.poll()
        assert tap_events() == []
        adapter._running = True
        adapter._reaction({"message_id": OURS})
        adapter._reaction({"message_id": "not-a-uuid"})
        await adapter.poll()
        assert [e["text"] for e in tap_events()] == [
            '[tapback: love on your message: "done"]'
        ]
        # A react on a tapback event has no text to land on: refused at once,
        # so the model replies in words instead.
        event = rows("SELECT id FROM main_thread_events ORDER BY seq")[-1]["id"]
        await running(main, event)
        assert await react(service) == {"error": "no_message"}
        assert rows("SELECT * FROM main_thread_reactions") == []
        await drain(adapter, clock)
        assert linq.reactions == []
        assert await main.next_outbound("imessage") is None

    asyncio.run(within(check()))


def test_a_failed_hint_read_waits_for_the_next_poll_and_overflow_is_counted():
    async def check():
        clock = Clock()
        linq = TapLinq()
        _main, _service, adapter, _, _ = await setup(linq, clock)
        clock.advance(hours=5)
        linq.ours(OURS, "done", ENABLED_AT.replace(hour=1), [reaction(SENDER, "love")])
        adapter._running = True
        adapter._reaction({"message_id": OURS})
        linq.read_fail += [(503, {})] * (RETRIES + 1)
        await adapter.poll()
        assert tap_events() == []
        await adapter.poll()
        assert linq.reads == [OURS] * (RETRIES + 2)
        assert len(tap_events()) == 1
        # A gone message is not read again.
        gone = "0a0a0a0a-1111-4222-8333-000000000002"
        adapter._reaction({"message_id": gone})
        linq.read_fail.append((404, {"error": {"code": 1}}))
        await adapter.poll()
        await adapter.poll()
        assert linq.reads.count(gone) == 1
        # Past HINTS waiting ids, a hint is dropped and counted.
        adapter._running = True
        for n in range(17):
            adapter._reaction({"message_id": f"0a0a0a0a-1111-4222-8333-{n:012d}"})
        assert adapter.status()["counts"]["hints_dropped"] == 1

    asyncio.run(within(check()))


def test_a_tapback_under_a_carrier_opt_out_starts_no_turn():
    async def check():
        clock = Clock()
        linq = TapLinq()
        _main, _service, adapter, _, _ = await setup(linq, clock)
        clock.advance(minutes=1)
        linq.inbound(1, "STOP", at=clock())
        await adapter.poll()
        clock.advance(minutes=1)
        linq.ours(OURS, QUESTION, clock(), [reaction(SENDER, "like")])
        await adapter.poll()
        assert rows("SELECT latest_stop_at IS NOT NULL AS stop FROM imessage_sync") == [
            {"stop": 1}
        ]
        assert tap_events() == []

    asyncio.run(within(check()))
