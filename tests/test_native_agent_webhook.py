import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import stat
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from nm_svc_agent import imessage, webhook
from nm_svc_agent.main_thread import host_context
from nm_svc_agent.webhook import SECRET_ENV, Webhooks
from test_native_agent_imessage import (
    CHAT,
    ENV,
    LINE,
    Fake,
    FakeLinq,
    events,
    setup,
    within,
)
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows

KEY = b"SENTINEL-webhook-signing-key-0123"
SECRET = "whsec_" + base64.b64encode(KEY).decode()
NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
PATH = "/webhooks/linq?version=2026-02-03"
RECEIVED = json.dumps({"event_type": "message.received", "data": {"id": "x"}}).encode()


def signed(body=RECEIVED, *, id="msg_1", at=NOW, key=KEY, extra=()):
    stamp = str(int(at.timestamp()))
    digest = hmac.new(key, f"{id}.{stamp}.".encode() + body, hashlib.sha256).digest()
    candidates = [*extra, "v1," + base64.b64encode(digest).decode()]
    return {
        "webhook-id": id,
        "webhook-timestamp": stamp,
        "webhook-signature": " ".join(candidates),
    }


def request(method="POST", path=PATH, headers=None, body=RECEIVED, *, length=True):
    head = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1"]
    if length:
        head.append(f"Content-Length: {len(body)}")
    head += [f"{k}: {v}" for k, v in (headers or {}).items()]
    return ("\r\n".join(head) + "\r\n\r\n").encode() + body


async def send(port, raw):
    """Send raw bytes; return the status code (None when closed without a reply)
    and the reply body."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(raw)
        await writer.drain()
        try:
            reply = await within(reader.read())
        except ConnectionResetError:  # closed with our bytes unread
            reply = b""
    finally:
        writer.close()
    if not reply:
        return None, b""
    head, _, body = reply.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), body


def receipts():
    if not rows("SELECT name FROM sqlite_master WHERE name='linq_webhook_receipts'"):
        return 0
    return len(rows("SELECT * FROM linq_webhook_receipts"))


class Listener:
    """A Webhooks listener on an ephemeral loopback port with a recording wake."""

    def __init__(self, environ=None, awake=True):
        self.wakes = 0
        self.failed = []
        self.reactions = []
        self.awake = awake
        environ = {SECRET_ENV: SECRET} if environ is None else environ
        self.hooks = Webhooks(
            {
                "message.received": lambda _data: self._wake(),
                "message.failed": self._failed,
                "reaction.added": self._react,
            },
            environ=environ,
            now=lambda: NOW,
        )

    def _wake(self):
        self.wakes += 1
        return self.awake

    def _failed(self, data):
        self.failed.append(data)
        return self._wake()

    def _react(self, data):
        self.reactions.append(data)
        return self.awake

    async def __aenter__(self):
        self.server = await self.hooks.serve("127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        self.server.close_clients()
        await within(self.server.wait_closed())


def test_valid_webhook_wakes_once_and_a_replay_is_acked_without_wake(caplog):
    caplog.set_level(logging.DEBUG, logger="nm_core")

    async def check():
        async with Listener() as listener:
            # A wrong candidate first: any matching `v1,` signature verifies.
            headers = signed(extra=["v1,AAAA", "v2,ignored"])
            assert await send(listener.port, request(headers=headers)) == (200, b"ok")
            assert listener.wakes == 1 and receipts() == 1
            assert await send(listener.port, request(headers=headers)) == (200, b"ok")
            assert listener.wakes == 1 and receipts() == 1
            # The prefix is optional.
            bare = Listener({SECRET_ENV: SECRET.removeprefix("whsec_")})
            async with bare:
                reply = await send(bare.port, request(headers=signed(id="msg_2")))
                assert reply == (200, b"ok") and bare.wakes == 1
            return listener.hooks.status()

    status = asyncio.run(within(check()))
    assert status["webhook_secret"] == "set"
    assert status["webhook_last_at"] == NOW.isoformat()
    assert status["webhook_counts"] == {"accepted": 1, "replayed": 1}
    for text in (
        json.dumps(status),
        caplog.text,
        json.dumps(rows("SELECT * FROM linq_webhook_receipts")),
    ):
        assert SECRET.removeprefix("whsec_") not in text and "msg_1" not in text


BIG = webhook.MAX_BODY + 1


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (request(path="/webhooks/other", headers=signed()), 404),
        (request(path="/agent/api/status", headers=signed()), 404),
        (request("GET", body=b"", headers=signed()), 405),
        (request(headers=signed(), length=False), 411),
        (
            request(headers={**signed(), "Transfer-Encoding": "chunked"}, length=False),
            400,
        ),
        (request(headers={**signed(), "Content-Length": "12"}), 400),  # repeated
        (request(headers={"Content-Length": "-1"}, length=False), 400),
        (b"garbage\r\n\r\n", 400),
        # Decided on the header alone: the body is never sent.
        (request(headers={**signed(), "Content-Length": str(BIG)}, length=False), 413),
        (
            request(headers={k: v for k, v in signed().items() if k != "webhook-id"}),
            401,
        ),
        (
            request(
                headers={k: v for k, v in signed().items() if k != "webhook-timestamp"}
            ),
            401,
        ),
        (
            request(
                headers={k: v for k, v in signed().items() if k != "webhook-signature"}
            ),
            401,
        ),
        (request(headers=signed(at=NOW - timedelta(seconds=301))), 401),
        (request(headers=signed(at=NOW + timedelta(seconds=301))), 401),
        (request(headers=signed(key=b"another key")), 401),
        (request(headers=signed(id="x" * 257)), 401),
        (request(headers={**signed(), "webhook-signature": "v1," + "A" * 2048}), 401),
        (request(body=RECEIVED + b" ", headers=signed()), 401),  # body changed
    ],
)
def test_rejections_wake_nothing_and_record_nothing(raw, code):
    async def check():
        async with Listener() as listener:
            status, body = await send(listener.port, raw)
            assert status == code
            assert b"msg_1" not in body and len(body) < 40
            assert listener.wakes == 0 and receipts() == 0
            assert sum(listener.hooks.status()["webhook_counts"].values()) == 1

    asyncio.run(within(check()))


def test_inside_the_tolerance_is_accepted():
    async def check():
        async with Listener() as listener:
            for n, delta in enumerate((-300, 300)):
                headers = signed(id=f"m{n}", at=NOW + timedelta(seconds=delta))
                assert (await send(listener.port, request(headers=headers)))[0] == 200
            assert listener.wakes == 2

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    ("value", "state"),
    [
        (None, "unset"),
        ("", "unset"),
        ("whsec_not*base64", "invalid"),
        ("whsec_", "invalid"),
    ],
)
def test_unset_or_invalid_secret_is_503(value, state):
    async def check():
        async with Listener({} if value is None else {SECRET_ENV: value}) as listener:
            assert (await send(listener.port, request(headers=signed())))[0] == 503
            assert listener.wakes == 0 and receipts() == 0
            status = listener.hooks.status()
            assert status["webhook_secret"] == state
            assert status["webhook_counts"] == {"secret_unset": 1}

    asyncio.run(within(check()))


def test_other_events_and_a_disabled_channel_are_recorded_without_wake():
    async def check():
        async with Listener() as listener:
            for n, event in enumerate(("message.read", "reaction.removed")):
                other = json.dumps({"event_type": event}).encode()
                headers = signed(other, id=f"msg_o{n}")
                reply = await send(listener.port, request(body=other, headers=headers))
                assert reply == (200, b"ok") and listener.wakes == 0
            assert receipts() == 2
            # A failed send wakes the poll too: it checks recent delivery status.
            failed = json.dumps({"event_type": "message.failed"}).encode()
            headers = signed(failed, id="msg_failed")
            reply = await send(listener.port, request(body=failed, headers=headers))
            assert reply == (200, b"ok") and listener.wakes == 1
            assert listener.failed == [None] and receipts() == 3
        async with Listener(awake=False) as off:
            headers = signed(id="msg_2")
            assert (await send(off.port, request(headers=headers)))[0] == 200
            assert receipts() == 4  # recorded; the stopped channel wakes nothing

    asyncio.run(within(check()))


def test_a_reaction_hands_only_its_data_object_to_its_handler():
    async def check():
        async with Listener() as listener:
            message_id = "feedbeef-1111-4222-8333-444455556666"
            datas = ({"message_id": message_id}, {"message_id": 7})
            for n, data in enumerate(datas):
                body = json.dumps(
                    {"event_type": "reaction.added", "data": data | {"x": "y"}}
                ).encode()
                headers = signed(body, id=f"msg_r{n}")
                reply = await send(listener.port, request(body=body, headers=headers))
                assert reply == (200, b"ok")
            assert listener.reactions == [d | {"x": "y"} for d in datas]
            assert listener.wakes == 0

    asyncio.run(within(check()))


def test_receipt_failure_is_500_and_old_receipts_are_pruned(monkeypatch):
    async def check():
        async with Listener() as listener:
            original = webhook._record

            def broken(*args):
                raise OSError("disk")

            monkeypatch.setattr(webhook, "_record", broken)
            assert (await send(listener.port, request(headers=signed())))[0] == 500
            assert listener.wakes == 0
            monkeypatch.setattr(webhook, "_record", original)
            await asyncio.to_thread(original, "old", NOW - timedelta(hours=25))
            assert (await send(listener.port, request(headers=signed())))[0] == 200
            assert listener.wakes == 1
            assert [
                r["webhook_digest"] for r in rows("SELECT * FROM linq_webhook_receipts")
            ] == [hashlib.sha256(b"msg_1").hexdigest()]

    asyncio.run(within(check()))


def test_slow_and_excess_clients_are_cut_off(monkeypatch):
    monkeypatch.setattr(webhook, "READ_SECONDS", 0.2)

    async def check():
        async with Listener() as listener:
            assert await send(listener.port, b"POST /webhooks/linq HTTP/1.1\r\n") == (
                None,
                b"",
            )
            idle = [
                await asyncio.open_connection("127.0.0.1", listener.port)
                for _ in range(webhook.CONCURRENCY)
            ]
            try:
                while not listener.hooks._slots.locked():
                    await asyncio.sleep(0.01)
                # Refused unread: the 503 can be lost to the reset.
                status, _ = await send(listener.port, request(headers=signed()))
                assert status in (503, None)
            finally:
                for _, writer in idle:
                    writer.close()
            counts = listener.hooks.status()["webhook_counts"]
            assert counts["busy"] == 1 and counts["timeout"] >= 1
            assert listener.wakes == 0

    asyncio.run(within(check()))


class CountingLinq(FakeLinq):
    def __init__(self):
        super().__init__()
        self.chat_reads = 0
        self.gate = None

    def __call__(self, method, target, body, headers, **bound):
        if method == "GET" and target.split("?")[0].endswith("/chats"):
            self.chat_reads += 1
            if self.gate is not None:
                assert self.gate.wait(5)
        return super().__call__(method, target, body, headers, **bound)


async def wait_for(condition):
    while not condition():
        await asyncio.sleep(0.01)


def test_webhook_wake_and_backstop_poll_admit_the_message_once(monkeypatch):
    monkeypatch.setattr(imessage, "WAKE_FOLLOW_UP_SECONDS", 0.1)
    monkeypatch.setattr(imessage, "POLL_SECONDS", 0.3)
    environ = {**ENV, SECRET_ENV: SECRET}

    async def check():
        linq = CountingLinq()
        _main, _service, adapter, linq, clock = await setup(linq, environ=environ)
        await adapter.poll()  # the first enable sets the floor
        assert adapter.wake() is False  # not running: nothing to wake
        stop = asyncio.Event()
        task = asyncio.create_task(adapter.run(stop))
        server = await adapter.webhooks.serve("127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            await wait_for(lambda: linq.chat_reads >= 2)  # the startup poll
            clock.advance(minutes=1)
            linq.inbound(1, at=clock())
            reads = linq.chat_reads
            headers = signed(at=clock())
            assert (await send(port, request(headers=headers)))[0] == 200
            await wait_for(lambda: events())
            # the follow-up poll and backstop polls read the same record again
            await wait_for(lambda: linq.chat_reads >= reads + 4)
            assert (await send(port, request(headers=headers)))[0] == 200  # replay
        finally:
            stop.set()
            server.close()
            await within(task)
            await within(server.wait_closed())
        assert len(events()) == 1
        assert len(rows("SELECT * FROM imessage_admission")) == 1
        status = adapter.status()
        # One read receipt for the one accepted text, despite the repeated reads.
        assert status["counts"] == {"accepted": 1, "cosmetic_sent": 1}
        assert linq.actions == [("POST", CHAT, "read")]
        assert status["webhook_counts"] == {"accepted": 1, "replayed": 1}

    asyncio.run(within(check()))


def test_wakes_during_a_poll_coalesce_into_one_more_poll(monkeypatch):
    from threading import Event

    monkeypatch.setattr(imessage, "WAKE_FOLLOW_UP_SECONDS", 60)
    monkeypatch.setattr(imessage, "POLL_SECONDS", 60)

    async def check():
        linq = CountingLinq()
        _main, _service, adapter, linq, _clock = await setup(linq)
        reads = linq.chat_reads
        linq.gate = Event()
        stop = asyncio.Event()
        task = asyncio.create_task(adapter.run(stop))
        try:
            await wait_for(lambda: linq.chat_reads == reads + 1)  # held in a poll
            assert all(adapter.wake() for _ in range(3))
            linq.gate.set()
            await wait_for(lambda: linq.chat_reads == reads + 2)
            await asyncio.sleep(0.3)
            assert linq.chat_reads == reads + 2
        finally:
            linq.gate.set()
            stop.set()
            await within(task)

    asyncio.run(within(check()))


# The operator CLI: only the fake transport, never the network.


def subscription(**changes):
    return {
        "id": "sub_1",
        "target_url": "https://example.invalid/webhooks/linq?version=2026-02-03",
        "subscribed_events": ["message.received"],
    } | changes


def test_subscribe_saves_the_secret_to_env_and_never_prints_it(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text(f"A=1\nLINQ_WEBHOOK_SECRET=old\n# note\n{SECRET_ENV} = older\n")
    os.chmod(env, 0o644)
    created = subscription(signing_secret=SECRET)
    fake = Fake((200, {"subscriptions": []}), (200, created))
    out = io.StringIO()
    code = imessage.main(
        ["subscribe", "https://example.invalid/"],
        environ=ENV,
        transport=fake,
        out=out,
        env_file=env,
    )
    assert code == 0, out.getvalue()
    assert env.read_text() == f"A=1\n# note\n{SECRET_ENV}={SECRET}\n"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert SECRET.removeprefix("whsec_") not in out.getvalue()
    assert "sub_1" in out.getvalue()
    assert [call[0] for call in fake.calls] == ["GET", "POST"]
    body = json.loads(fake.calls[1][2])
    assert body == {
        "target_url": "https://example.invalid/webhooks/linq?version=2026-02-03",
        "subscribed_events": [
            "message.received",
            "message.failed",
            "reaction.added",
            "chat.typing_indicator.started",
            "chat.typing_indicator.stopped",
        ],
        "phone_numbers": [LINE],
    }
    assert fake.calls[1][1] == "/api/partner/v3/webhook-subscriptions"
    assert list(tmp_path.iterdir()) == [env]  # no temporary file left

    # The .env write fails after Linq created the subscription: name it so the
    # operator can delete it and rerun, exit nonzero, never print the secret.
    fake = Fake((200, {"subscriptions": []}), (200, created))
    missing = tmp_path / "missing" / ".env"
    code = imessage.main(
        ["subscribe", "https://example.invalid/"],
        environ=ENV,
        transport=fake,
        out=out,
        env_file=missing,
    )
    error = capsys.readouterr().err
    assert code == 1 and not missing.parent.exists()
    assert "sub_1" in error and "webhooks/linq" in error and "delete" in error
    assert SECRET.removeprefix("whsec_") not in error + out.getvalue()


def test_subscribe_retries_without_the_number_filter_on_2006(tmp_path):
    env = tmp_path / ".env"
    fake = Fake(
        (200, {"subscriptions": [subscription(target_url="https://other.invalid/x")]}),
        (403, {"error": {"code": 2006}}),
        (200, subscription(signing_secret=SECRET)),
    )
    out = io.StringIO()
    assert (
        imessage.main(
            ["subscribe", "https://example.invalid/webhooks/linq"],
            environ=ENV,
            transport=fake,
            out=out,
            env_file=env,
        )
        == 0
    )
    first, second = (json.loads(call[2]) for call in fake.calls[1:])
    assert first["phone_numbers"] == [LINE] and "phone_numbers" not in second
    assert env.read_text() == f"{SECRET_ENV}={SECRET}\n"


@pytest.mark.parametrize(
    ("url", "responses"),
    [
        ("http://example.invalid/", ()),
        ("https://example.invalid/?a=1", ()),
        ("example.invalid", ()),
        # an existing subscription for the URL that cannot be read
        (
            "https://example.invalid",
            ((200, {"subscriptions": [subscription(subscribed_events=None)]}),),
        ),
        # adding events fails: nothing is written either
        (
            "https://example.invalid",
            ((200, {"subscriptions": [subscription()]}), (400, {})),
        ),
        # a 5xx create is never retried, and nothing is written
        ("https://example.invalid", ((200, {"subscriptions": []}), (500, {}))),
        # no valid signing secret in the answer
        (
            "https://example.invalid",
            ((200, {"subscriptions": []}), (200, subscription(signing_secret="*"))),
        ),
    ],
)
def test_subscribe_refusals_write_nothing(tmp_path, url, responses):
    env = tmp_path / ".env"
    fake = Fake(*responses)
    out = io.StringIO()
    code = imessage.main(
        ["subscribe", url], environ=ENV, transport=fake, out=out, env_file=env
    )
    assert code != 0 and not env.exists() and not fake.responses


def test_subscribe_again_adds_missing_events_in_place(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"{SECRET_ENV}={SECRET}\n")
    fake = Fake((200, {"subscriptions": [subscription()]}), (200, subscription()))
    out = io.StringIO()
    code = imessage.main(
        ["subscribe", "https://example.invalid"],
        environ=ENV,
        transport=fake,
        out=out,
        env_file=env,
    )
    assert code == 0, out.getvalue()
    assert [call[:2] for call in fake.calls] == [
        ("GET", "/api/partner/v3/webhook-subscriptions"),
        ("PUT", "/api/partner/v3/webhook-subscriptions/sub_1"),
    ]
    assert json.loads(fake.calls[1][2]) == {
        "subscribed_events": [
            "message.received",
            "message.failed",
            "reaction.added",
            "chat.typing_indicator.started",
            "chat.typing_indicator.stopped",
        ]
    }
    assert env.read_text() == f"{SECRET_ENV}={SECRET}\n"  # the secret stays
    assert (
        "added message.failed,reaction.added,chat.typing_indicator.started"
        in out.getvalue()
    )

    # Up to date: nothing is sent, and a rerun is not an error.
    full = subscription(subscribed_events=list(imessage.SUBSCRIBED_EVENTS))
    fake = Fake((200, {"subscriptions": [full]}))
    code = imessage.main(
        ["subscribe", "https://example.invalid"],
        environ=ENV,
        transport=fake,
        out=out,
        env_file=env,
    )
    assert code == 0 and [call[0] for call in fake.calls] == ["GET"]
    assert "up to date" in out.getvalue()


def test_subscriptions_is_get_only_and_prints_no_secret():
    fake = Fake((200, {"subscriptions": [subscription(signing_secret=SECRET)]}))
    out = io.StringIO()
    assert imessage.main(["subscriptions"], environ=ENV, transport=fake, out=out) == 0
    assert [call[0] for call in fake.calls] == ["GET"]
    assert "sub_1" in out.getvalue() and "message.received" in out.getvalue()
    assert SECRET not in out.getvalue()
    assert imessage.main(["subscribe"], environ=ENV, transport=fake, out=out) == 2


# The sender's typing (A7): a verified hint that holds a just-sent text back
# from dispatch, bounded per event. Fake clock; the adapter runs for real.


STATES = "SELECT state FROM main_thread_events ORDER BY seq"


def typing(kind, chat_id=CHAT):
    return json.dumps(
        {"event_type": f"chat.typing_indicator.{kind}", "data": {"chat_id": chat_id}}
    ).encode()


class Typing:
    """A running adapter with its webhook listener and a fake clock."""

    def __init__(self, monkeypatch):
        monkeypatch.setattr(imessage, "WAKE_FOLLOW_UP_SECONDS", 60)
        monkeypatch.setattr(imessage, "POLL_SECONDS", 60)
        self.sent = 0

    async def __aenter__(self):
        linq = CountingLinq()
        environ = {**ENV, SECRET_ENV: SECRET}
        self.main, self.service, self.adapter, self.linq, self.clock = await setup(
            linq, environ=environ
        )
        await self.adapter.poll()  # the first enable sets the floor
        self.service.runner._hold = self.adapter.dispatch_hold  # this adapter
        self.stop = asyncio.Event()
        reads = linq.chat_reads
        self.task = asyncio.create_task(self.adapter.run(self.stop))
        self.server = await self.adapter.webhooks.serve("127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        await wait_for(lambda: linq.chat_reads > reads)  # the startup poll
        self.clock.advance(minutes=1)
        return self

    async def __aexit__(self, *exc):
        self.stop.set()
        self.server.close()
        await within(self.task)
        await within(self.server.wait_closed())

    async def post(self, body):
        self.sent += 1
        headers = signed(body, id=f"evt_{self.sent}", at=self.clock())
        assert (await send(self.port, request(headers=headers, body=body)))[0] == 200

    async def text(self, n):
        self.linq.inbound(n, f"text {n}", at=self.clock())
        assert self.adapter.wake()
        await wait_for(lambda: len(events()) >= n)

    async def hold(self):
        return self.adapter.dispatch_hold(await self.main.dispatch_queue())

    async def claim(self):
        """The runner's claim: its hold check, then claim_next."""
        wait = await self.service.runner._held_back()
        assert not wait
        return await self.main.claim_next()

    def advance(self, seconds):
        self.clock.advance(seconds=seconds)


def test_typing_holds_a_just_sent_text_at_most_the_bound(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="nm_core")

    async def check():
        async with Typing(monkeypatch) as t:
            await t.text(1)
            assert await t.hold() == pytest.approx(3)  # base debounce: 3 s
            t.advance(1)
            await t.post(typing("started"))
            assert await t.hold() == pytest.approx(19)  # clamped to head.sent_at + 20 s
            t.advance(10)
            await t.post(typing("started"))  # a refresh does not extend the bound
            assert await t.hold() == pytest.approx(9)
            t.advance(9)
            assert await t.hold() == 0  # head.sent_at + 20 s reached: go
            return t.adapter.status()

    status = asyncio.run(within(check()))
    assert status["counts"]["typing_started"] == 2
    assert status["counts"]["typing_held"] == 2
    assert status["webhook_counts"]["accepted"] == 2  # the two typing hints
    assert CHAT not in caplog.text and CHAT not in json.dumps(status)


def test_a_follow_up_during_the_hold_joins_the_held_turn(monkeypatch):
    """The head and the follow-up the sender typed are one turn: follow-up
    extends the 3 s base debounce, then claim joins both with no queued notice."""

    async def check():
        async with Typing(monkeypatch) as t:
            await t.text(1)
            t.advance(1)
            await t.post(typing("started"))
            first = await t.hold()
            t.advance(5)
            await t.text(2)
            assert "notice_queued" not in t.adapter.status()["counts"]
            assert first == pytest.approx(19)
            # The older typing belonged to text 2; only the 3 s base debounce remains.
            assert await t.hold() == pytest.approx(3)
            t.advance(3)
            assert await t.hold() == 0
            head, second = rows(
                "SELECT id,sent_at FROM main_thread_events ORDER BY seq"
            )
            delivery = await t.claim()
            assert delivery.id == head["id"]
            assert delivery.joined == ((second["id"], second["sent_at"]),)
            assert delivery.text == (
                f"[{head['sent_at']}] text 1\n[{second['sent_at']}] text 2"
            )
            assert host_context(delivery)["data"]["joined"] == [
                {"event_id": second["id"], "sent_at": second["sent_at"]}
            ]
            assert [e["state"] for e in events()] == ["dispatching", "joined"]
            assert (await t.main.queue())["queue"] == []
            assert rows("SELECT event_id,head_id FROM main_thread_joins") == [
                {"event_id": second["id"], "head_id": head["id"]}
            ]

    asyncio.run(within(check()))


def test_a_tapback_never_holds_and_is_never_joined(monkeypatch):
    """Only the sender's texts hold or join: a tapback queued during a typing
    hold ends the typing extension (leaving only the head's 3 s base debounce)
    and stays its own event after the turn; a tapback head never waits or joins."""

    async def check():
        async with Typing(monkeypatch) as t:
            await t.text(1)
            t.advance(1)
            await t.post(typing("started"))
            assert await t.hold() == pytest.approx(19)
            thread = events()[0]["external_thread"]
            tap = await t.main.enqueue(
                replace(
                    web_event("tap", stamp=0),
                    channel="imessage",
                    external_thread=thread,
                    external_message_id="tapback-1",
                    sent_at=t.clock(),
                )
            )
            # Tapback ends typing extension; head still finishes its 3 s base debounce.
            assert await t.hold() == pytest.approx(2)
            t.advance(2)
            assert await t.hold() == 0
            assert (await t.claim()).joined == ()
            assert [e["state"] for e in events()] == ["dispatching", "queued"]
            t.advance(1)
            await t.text(3)  # a text behind the tapback
            await t.post(typing("started"))
            queued = await t.main.dispatch_queue()
            assert len(queued) == 2 and queued[0]["event_id"] == tap.id
            assert t.adapter.dispatch_hold(queued[:1]) == 0
            assert await t.main.will_join(queued[1]["event_id"]) is False

    asyncio.run(within(check()))


def test_a_follow_up_after_the_claim_is_its_own_turn(monkeypatch):
    async def check():
        async with Typing(monkeypatch) as t:
            await t.text(1)
            t.advance(1)
            await t.post(typing("started"))
            assert await t.hold() == pytest.approx(19)
            t.advance(19)
            first = await t.claim()  # held the whole bound: it goes alone
            assert first.joined == () and first.text == "text 1"
            await t.text(2)
            # The notice goes out after the event row commits.
            await wait_for(lambda: t.adapter.status()["counts"].get("notice_queued"))
            assert t.adapter.status()["counts"]["notice_queued"] == 1
            assert [e["state"] for e in events()] == ["dispatching", "queued"]

    asyncio.run(within(check()))


def test_a_typing_stop_releases_the_hold_after_the_poll_it_wakes(monkeypatch):
    """Linq may send the stop with the follow-up text: the poll the stop wakes
    admits that text before removing the typing extension; base debounce stays."""

    async def check():
        async with Typing(monkeypatch) as t:
            await t.text(1)
            t.advance(1)
            await t.post(typing("started"))
            assert await t.hold() == pytest.approx(19)
            t.service.runner.wake.clear()
            reads = t.linq.chat_reads
            t.linq.gate = threading.Event()  # hold the woken poll at its chat read
            t.linq.inbound(2, "text 2", at=t.clock())  # not admitted yet
            await t.post(typing("stopped"))
            await wait_for(lambda: t.linq.chat_reads > reads)
            assert await t.hold() == pytest.approx(19)  # still held while the poll runs
            assert not t.service.runner.wake.is_set()
            t.linq.gate.set()
            await wait_for(t.service.runner.wake.is_set)  # released after it
            assert len(events()) == 2
            # Typing cleared; base debounce of text 2 (sent at t=1) remains 3 s.
            assert await t.hold() == pytest.approx(3)
            t.advance(3)
            assert await t.hold() == 0
            assert [e["state"] for e in events()] == ["queued", "queued"]
            assert (await t.claim()).joined != ()
            assert [e["state"] for e in events()] == ["dispatching", "joined"]
            assert t.adapter.status()["counts"]["typing_stopped"] == 1
            assert t.adapter._sender_typing is None

    asyncio.run(within(check()))


def test_typing_expires_and_older_typing_is_ignored(monkeypatch):
    monkeypatch.setattr(imessage, "SENDER_TYPING_TTL", timedelta(seconds=10))

    async def check():
        async with Typing(monkeypatch) as t:
            await t.post(typing("started"))  # typing of the text itself
            t.advance(2)
            await t.text(1)
            # Older typing is ignored: only the 3 s base debounce applies.
            assert await t.hold() == pytest.approx(3)
            t.advance(1)
            await t.post(typing("started"))
            # Active typing extends to typing + 10 s (before head.sent_at + 20 s).
            assert await t.hold() == pytest.approx(10)
            t.advance(5)
            assert await t.hold() == pytest.approx(5)
            t.advance(5)
            assert await t.hold() == 0

    asyncio.run(within(check()))


def test_web_events_never_wait_and_other_chats_are_ignored(monkeypatch):
    async def check():
        async with Typing(monkeypatch) as t:
            await t.text(1)
            t.advance(1)
            await t.post(
                typing("started", chat_id="0ther000-1111-4222-8333-444455556666")
            )
            await t.post(
                json.dumps({"event_type": "chat.typing_indicator.started"}).encode()
            )
            await t.post(typing("started", chat_id=["not", "a", "chat"]))
            # Ignored typing hints do not extend past the 3 s base debounce.
            assert await t.hold() == pytest.approx(2)
            assert t.adapter.status()["counts"]["typing_ignored"] == 3
            await t.post(typing("started"))
            assert await t.hold() == pytest.approx(19)
            web = replace(web_event(1), sent_at=t.clock())
            assert (await t.main.enqueue(web)).state == "accepted"
            # Queued web event ends typing extension; head finishes its 3 s debounce.
            assert await t.hold() == pytest.approx(2)
            t.advance(2)
            assert await t.hold() == 0
            # ... and never joins the text's turn
            assert (await t.claim()).joined == ()
            assert [e["state"] for e in rows(STATES)] == ["dispatching", "queued"]
            # a web event at the head never waits either
            head = {"channel": "web", "sent_at": "x", "event_id": "w"}
            assert t.adapter.dispatch_hold([head]) == 0

    asyncio.run(within(check()))


def test_typing_hints_are_ignored_while_the_adapter_is_stopped():
    async def check():
        _main, _service, adapter, _linq, _clock = await setup()
        assert adapter.webhooks._handlers  # wired
        handled = adapter.webhooks._handlers[imessage.TYPING_STARTED]({"chat_id": CHAT})
        assert handled is False and adapter.status()["counts"] == {"typing_ignored": 1}
        assert set(adapter.webhooks._handlers) == set(imessage.SUBSCRIBED_EVENTS)

    asyncio.run(within(check()))
