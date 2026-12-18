"""iMessage reply threading both ways (NM-257 A4): a reply in names its target;
reply.thread sends this turn's texts as a reply to the text that started it."""

import asyncio
import json
import logging

import pytest
from nm_svc_agent import reply_thread, tapback
from nm_svc_agent.imessage import IMessageAdapter, chunks, inbound
from nm_svc_agent.main_thread import ReplyRefused
from nm_svc_agent.registry import RegistryError
from test_native_agent_imessage import (
    CHAT,
    ENV,
    OTHER_CHAT,
    SECRETS,
    Fake,
    FakeLinq,
    config,
    message,
    reply,
    setup,
    within,
)
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows
from test_native_agent_media import runner_for_writes, running

OURS = "e0000000-0000-4000-8000-0000000000a1"
THEIRS = "e0000000-0000-4000-8000-0000000000a2"
ELSEWHERE = "e0000000-0000-4000-8000-0000000000a3"
UNKNOWN = "e0000000-0000-4000-8000-0000000000a4"


class ThreadLinq(FakeLinq):
    """FakeLinq that answers GET /messages/{id} and keeps every send body."""

    def __init__(self):
        super().__init__()
        self.records = {}  # message id -> record for GET /messages/{id}
        self.gets = []
        self.bodies = []

    def __call__(self, method, target, body, headers, deadline=None):
        path = target.split("?")[0].removeprefix("/api/partner/v3")
        if method == "GET" and path.startswith("/messages/"):
            id = path.rsplit("/", 1)[1]
            self.gets.append(id)
            if id not in self.records:
                answer = {"error": {"status": 404, "code": 2002, "message": "x"}}
                return 404, {}, json.dumps(answer).encode()
            return 200, {}, json.dumps(self.records[id]).encode()
        if method == "POST" and body and not path.endswith(("/read", "/typing")):
            self.bodies.append(json.loads(body)["message"])
        return super().__call__(method, target, body, headers, deadline)


def target(id, text, *, mine, chat_id=CHAT):
    return message(
        id=id, chat_id=chat_id, is_from_me=mine, parts=[{"type": "text", "value": text}]
    )


async def texted(adapter, linq, clock, n, text, **changes):
    clock.advance(minutes=1)
    id = linq.inbound(n, text, at=clock(), **changes)
    await adapter.poll()
    return rows(
        "SELECT id,text FROM main_thread_events WHERE external_message_id=?", (id,)
    )[0]


async def thread(service):
    return await runner_for_writes(service)._mutate(reply_thread.prepare({}), ["h"])


def test_inbound_reads_only_a_uuid_reply_target_other_than_itself():
    allow = config().allowlist
    found = inbound(message(reply_to={"message_id": OURS}), CHAT, allow)
    assert found.reply_to == OURS
    for value in (None, "x", {"message_id": "x"}, {"message_id": message()["id"]}):
        assert inbound(message(reply_to=value), CHAT, allow).reply_to is None


def test_a_reply_in_gets_a_context_line_with_the_start_of_the_target(caplog):
    caplog.set_level(logging.DEBUG)

    async def check():
        linq = ThreadLinq()
        _main, _service, adapter, _, clock = await setup(linq)
        long = "the build " + "x" * 200
        linq.records[OURS] = target(OURS, long, mine=True)
        linq.records[THEIRS] = target(THEIRS, "  buy\n milk ", mine=False)
        linq.records[ELSEWHERE] = target(
            ELSEWHERE, "other", mine=True, chat_id=OTHER_CHAT
        )
        ours = await texted(
            adapter, linq, clock, 1, "why?", reply_to={"message_id": OURS}
        )
        snippet = long[:120]
        assert ours["text"] == f'[in reply to your message: "{snippet}"]\nwhy?'
        theirs = await texted(
            adapter, linq, clock, 2, "done", reply_to={"message_id": THEIRS}
        )
        assert theirs["text"] == '[in reply to my message: "buy milk"]\ndone'
        # An unknown target and one in another chat get no line.
        unknown = await texted(
            adapter, linq, clock, 3, "huh", reply_to={"message_id": UNKNOWN}
        )
        elsewhere = await texted(
            adapter, linq, clock, 4, "eh", reply_to={"message_id": ELSEWHERE}
        )
        plain_text = await texted(adapter, linq, clock, 5, "hi")
        assert [unknown["text"], elsewhere["text"], plain_text["text"]] == [
            "huh",
            "eh",
            "hi",
        ]
        # Each target is read once, and a re-poll of an admitted text reads none.
        await adapter.poll()
        assert linq.gets == [OURS, THEIRS, UNKNOWN, ELSEWHERE]
        assert adapter.status()["state"] == "ready"

    asyncio.run(within(check()))
    for value in (*SECRETS, OURS, UNKNOWN, "buy milk", "the build"):
        assert value not in caplog.text


def test_reply_thread_sends_every_text_of_the_turn_as_a_reply_to_its_event():
    async def check():
        linq = ThreadLinq()
        main, service, adapter, _, clock = await setup(linq)
        first = await texted(adapter, linq, clock, 1, "one")
        await running(main, first["id"])
        assert await thread(service) == {"threaded": True}
        long = "word " * 500  # two texts
        turn = await reply(main, first["id"], long)
        # An unthreaded event after it is sent plain.
        second = await texted(adapter, linq, clock, 2, "two")
        await reply(main, second["id"], "plain", cursor=turn)
        for _ in range(4):
            await adapter.drain()
            clock.advance(seconds=3)
        assert [b["parts"][0]["value"] for b in linq.bodies] == [
            *chunks(long),
            "plain",
        ]
        event = rows(
            "SELECT external_message_id FROM main_thread_events WHERE id=?",
            (first["id"],),
        )[0]["external_message_id"]
        assert [b.get("reply_to") for b in linq.bodies] == [
            {"message_id": event},
            {"message_id": event},
            None,
        ]

    asyncio.run(within(check()))


def test_reply_thread_result_and_refusals():
    async def check():
        main, service, *_ = await setup(ThreadLinq())
        # No active event.
        assert await thread(service) == {"error": "no_active_event"}
        # A web event.
        web = await main.enqueue(web_event("w"))
        await running(main, web.id)
        assert await thread(service) == {"error": "not_texted"}
        assert rows("SELECT * FROM main_thread_threaded") == []
        audit = rows("SELECT tool,result FROM audit_events ORDER BY rowid")
        assert {a["tool"] for a in audit} == {"reply.thread"}
        assert [a["result"] for a in audit] == [None, "failed", None, "failed"]
        with pytest.raises(RegistryError) as raised:
            reply_thread.prepare({"message_id": CHAT})
        assert raised.value.code == "invalid_params"

    asyncio.run(within(check()))


def test_reply_thread_on_a_tapback_event_or_an_inactive_event_is_refused():
    async def check():
        linq = ThreadLinq()
        main, service, adapter, *_ = await setup(linq)
        # A sender's tapback started this event: its id names no Linq message.
        tap = await main.enqueue(
            web_event(f"{tapback.EVENT_PREFIX}d1", channel="imessage", route=CHAT)
        )
        queued = await main.enqueue(web_event("q", channel="imessage", route=CHAT))
        await running(main, tap.id)
        assert await thread(service) == {"error": "no_message"}
        await reply(main, tap.id, "words")
        await adapter.drain()
        assert [b.get("reply_to") for b in linq.bodies] == [None]
        # Only the active event can be marked, checked in the write itself.
        with pytest.raises(ReplyRefused) as raised:
            await main.thread_replies(queued.id)
        assert raised.value.code == "no_active_event"
        assert rows("SELECT * FROM main_thread_threaded") == []

    asyncio.run(within(check()))


def test_a_threaded_reply_resumes_threaded_after_a_restart_and_marks_once():
    async def check():
        linq = ThreadLinq()
        main, service, adapter, _, clock = await setup(linq)
        event = await texted(adapter, linq, clock, 1, "one")
        await running(main, event["id"])
        assert await thread(service) == {"threaded": True}
        assert await thread(service) == {"threaded": True}  # same as once
        assert len(rows("SELECT * FROM main_thread_threaded")) == 1
        long = "word " * 500
        await reply(main, event["id"], long)
        await adapter.drain()
        assert len(linq.bodies) == 1
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        clock.advance(seconds=3)
        await restarted.drain()
        assert [b["parts"][0]["value"] for b in linq.bodies] == chunks(long)
        assert len({b["idempotency_key"] for b in linq.bodies}) == 2
        assert all(b["reply_to"] for b in linq.bodies)
        assert await main.next_outbound("imessage") is None

    asyncio.run(within(check()))


def test_send_text_carries_only_a_uuid_reply_target():
    sent = "e0000000-0000-4000-8000-000000000001"
    fake = Fake((200, {"chat_id": CHAT, "message": {"id": sent}}))
    client = fake.client()
    with pytest.raises(ValueError):
        client.send_text(CHAT, "hi", "k1", "not-a-uuid")
    assert fake.calls == []
    assert client.send_text(CHAT, "hi", "k1", OURS) == sent
    assert json.loads(fake.calls[0][2])["message"]["reply_to"] == {"message_id": OURS}


def test_a_retried_threaded_text_stays_threaded():
    async def check():
        linq = ThreadLinq()
        main, service, adapter, _, clock = await setup(linq)
        event = await texted(adapter, linq, clock, 1, "one")
        await running(main, event["id"])
        assert await thread(service) == {"threaded": True}
        await reply(main, event["id"], "answer")
        await adapter.drain()
        sent = linq.ids[linq.posts[-1]]
        linq.records[sent] = {"id": sent, "delivery_status": "failed"}
        clock.advance(minutes=1)
        await adapter.poll()
        await adapter.drain()
        assert [b["parts"][0]["value"] for b in linq.bodies] == ["answer", "answer"]
        first, retry = linq.bodies
        assert retry["idempotency_key"] != first["idempotency_key"]
        assert retry["reply_to"] == first["reply_to"] is not None

    asyncio.run(within(check()))
