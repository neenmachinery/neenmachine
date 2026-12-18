"""reply.attach (NM-257 S5): path checks, the turn's order, and the Linq pre-upload."""

import asyncio
import json
import logging
import os
from datetime import timedelta
from types import SimpleNamespace

import pytest
from nm_svc_agent import media
from nm_svc_agent.imessage import IMessageAdapter
from nm_svc_agent.main_service import _recent
from nm_svc_agent.main_thread import ReplayTurn
from nm_svc_agent.steps import Call
from test_native_agent_imessage import (
    CHAT,
    ENV,
    SECRETS,
    Clock,
    FakeLinq,
    notices,
    setup,
    text_event,
    within,
)
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
UPLOAD_HOST = "uploads.example.test"
SIGNATURE = "X-Amz-Signature=SENTINEL-UPLOAD-SIG"


def workspace():
    root = media.roots()[0]
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def artifacts(monkeypatch):
    """A fake loopback artifacts service: uploads become artifacts in a dict."""
    store = {}

    def upload(name, mime, data):
        id = f"art{len(store)}"
        store[id] = {"id": id, "name": name, "mime": mime, "size": len(data)}, data
        return store[id][0]

    def artifact(id):
        if id not in store:
            raise media.Refused("not_found")
        return store[id][0]

    monkeypatch.setattr(media, "upload", upload)
    monkeypatch.setattr(media, "artifact", artifact)
    monkeypatch.setattr(media, "content", lambda id: store[id][1])
    return store


class MediaLinq(FakeLinq):
    """FakeLinq plus attachments: create, the presigned PUT, media sends, delete."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.log = []  # ("text", value) | ("create", id) | ("put", id) | ...
        self.put_fail = []  # statuses for the next PUTs
        self.put_down = False  # every PUT fails on the network
        self.media_fail = []  # statuses for the next media sends

    def __call__(self, method, target, body, headers, deadline=None, host=None):
        path = target.split("?")[0]
        if host is not None:
            assert (method, host) == ("PUT", UPLOAD_HOST)
            assert "Authorization" not in headers and SIGNATURE in target
            assert headers == {"Content-Type": "image/png", "Content-Length": "72"}
            if self.put_down:
                raise OSError("unreachable")
            if self.put_fail:
                return self.put_fail.pop(0), {}, b""
            self.log.append(("put", path.rsplit("/", 1)[-1], body))
            return 200, {}, b""
        path = path.removeprefix("/api/partner/v3")
        if method == "POST" and path == "/attachments":
            sent = json.loads(body)
            id = f"a77ac400-1111-4222-8333-{len(self.log):012d}"
            self.log.append(("create", id, sent))
            expires = self.clock() + timedelta(minutes=15)
            answer = {
                "attachment_id": id,
                "upload_url": f"https://{UPLOAD_HOST}/up/{id}?{SIGNATURE}",
                "download_url": f"https://cdn.linqapp.com/x/{id}",
                "http_method": "PUT",
                "expires_at": expires.isoformat().replace("+00:00", "Z"),
                "required_headers": {
                    "Content-Type": sent["content_type"],
                    "Content-Length": str(sent["size_bytes"]),
                },
            }
            return 201, {}, json.dumps(answer).encode()
        if method == "DELETE" and path.startswith("/attachments/"):
            self.log.append(("delete", path.rsplit("/", 1)[-1]))
            return 204, {}, b""
        if method == "POST" and path.endswith("/messages"):
            part = json.loads(body)["message"]["parts"][0]
            if part["type"] == "media":
                if self.media_fail:
                    return self.media_fail.pop(0), {}, b"{}"
                self.log.append(("media", part["attachment_id"]))
                reply = {"chat_id": CHAT, "message": {"id": CHAT}}
                return 200, {}, json.dumps(reply).encode()
            self.log.append(("text", part["value"]))
        return super().__call__(method, target, body, headers, deadline)

    def steps(self):
        return [entry[0] for entry in self.log]


def attach_call(n, replies_before, value):
    """The zeta history of one reply.attach call and its MCP result."""
    result = {"content": json.dumps({"ok": True, "receipt": value})}
    arguments = {"action": "reply.attach", "params": {"path": "x"}}
    return Call(
        replies_before, f"attach-{n}", "nm__nm_write", arguments, False, "done", result
    )


def runner_for_writes(service):
    """The service's runner, bound as if the root's MCP binding were live."""
    runner = service.runner
    runner._client = SimpleNamespace(reader=SimpleNamespace(done=lambda: False))
    runner.tools = SimpleNamespace(valid=lambda headers: True)
    return runner


async def attach(service, **params):
    return await runner_for_writes(service)._mutate(media.prepare(params), ["h"])


async def project(main, event, replies, steps):
    delivery = rows("SELECT delivery_id FROM main_thread_events WHERE id=?", (event,))
    turn = ReplayTurn(
        "t-" + event, "completed", delivery[0]["delivery_id"], replies, steps=steps
    )
    await main.project("root", None, [turn], turn.id)


async def running(main, event):
    if (await main.active()) is None:
        await main.claim_next()
    await main.transition(event, "running")


async def drain(adapter, clock, times=6):
    for _ in range(times):
        await adapter.drain()
        clock.advance(seconds=3)


# path checks


def test_a_path_must_be_an_attachable_regular_file_under_the_agent_roots(tmp_path):
    root = workspace()
    (root / "shot.png").write_bytes(PNG)
    assert media.read_path("shot.png", media.roots()) == ("shot.png", "image/png", PNG)
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    (root / "escape.png").symlink_to(outside)
    (root / "fake.png").write_text("not an image")
    (root / "tool.exe").write_bytes(b"MZ")
    big = root / "big.pdf"
    with big.open("wb") as file:
        file.write(b"%PDF-")
        file.truncate(media.MAX_BYTES + 1)
    for name in ("secrets", "accounts"):
        (root / name).mkdir()
        (root / name / "a.png").write_bytes(PNG)
    for name in (".env.txt", "api_key.txt", "credentials.csv"):
        (root / name).write_text("a")
    os.mkfifo(root / "pipe.txt")
    cases = {
        str(outside): "path_refused",
        "escape.png": "path_refused",  # a link that leaves the roots
        "missing.png": "not_found",
        "fake.png": "unsupported_type",
        "tool.exe": "unsupported_type",
        "big.pdf": "too_large",
        "secrets/a.png": "path_refused",
        "accounts/a.png": "path_refused",
        ".env.txt": "path_refused",
        "api_key.txt": "path_refused",
        "credentials.csv": "path_refused",
        "pipe.txt": "path_refused",
    }
    for path, code in cases.items():
        with pytest.raises(media.Refused) as refused:
            media.read_path(path, media.roots())
        assert refused.value.code == code, path


def test_params_take_exactly_one_source():
    for params in (
        {},
        {"path": "a.png", "artifact_id": "x"},
        {"path": 1},
        {"url": "x"},
    ):
        with pytest.raises(media.RegistryError):
            media.prepare(params)
    assert media.outbound_name("../../a b/My Shot (1).PNG") == "My_Shot_1.png"
    assert media.outbound_name("..png") == "attachment.png"


# the attach and the turn


def test_an_attach_without_an_active_event_is_refused_and_audited(artifacts):
    async def check():
        _main, service, *_ = await setup()
        (workspace() / "shot.png").write_bytes(PNG)
        value = await attach(service, path="shot.png")
        assert value == {"error": "no_active_event"}
        assert artifacts == {} and rows("SELECT * FROM main_thread_media") == []
        audit = rows("SELECT type,tool,summary,result FROM audit_events ORDER BY rowid")
        assert audit == [
            {
                "type": "dispatched",
                "tool": "reply.attach",
                "summary": "Attach a file to the reply (reply.attach)",
                "result": None,
            },
            {
                "type": "result",
                "tool": "reply.attach",
                "summary": "Action finished",
                "result": "failed",
            },
        ]

    asyncio.run(within(check()))


def test_a_texted_attach_is_one_artifact_sent_after_the_text_before_it(
    artifacts, caplog
):
    caplog.set_level(logging.DEBUG)

    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        path = str(workspace() / "shot.png")
        (workspace() / "shot.png").write_bytes(PNG)
        value = await attach(service, path=path)
        assert value == {
            "id": value["id"],
            "artifact_id": "art0",
            "name": "shot.png",
            "mime": "image/png",
            "size": len(PNG),
        }
        assert list(artifacts) == ["art0"]
        audit = rows("SELECT summary,result FROM audit_events ORDER BY rowid")
        assert [a["result"] for a in audit] == [None, "done"]
        assert not any(path in a["summary"] for a in audit)
        steps = (attach_call(1, 1, value),)
        await project(main, event, (("r1", "before"), ("r2", "after")), steps)
        outbound = rows(
            "SELECT payload,media_id FROM main_thread_outbound ORDER BY seq"
        )
        assert outbound == [
            {"payload": "before", "media_id": None},
            {"payload": "attached shot.png", "media_id": value["id"]},
            {"payload": "after", "media_id": None},
        ]
        messages, _ = await main._db(lambda db: _recent(db, main.conversation_id))
        shown = [m for m in messages if m["role"] == "assistant"]
        assert [m["text"] for m in shown] == ["before", "attached shot.png", "after"]
        assert shown[1]["attachment"] == {
            "artifact_id": "art0",
            "name": "shot.png",
            "mime": "image/png",
            "size": len(PNG),
        }
        assert "attachment" not in shown[0]
        await drain(adapter, clock)
        attachment = linq.log[1][1]
        assert linq.steps() == ["text", "create", "put", "media", "text"]
        assert linq.log[1][2] == {
            "filename": "shot.png",
            "content_type": "image/png",
            "size_bytes": len(PNG),
        }
        assert linq.log[2][1:] == (attachment, PNG)
        assert linq.log[3] == ("media", attachment)
        assert await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM imessage_media") == []
        # Deleted from Linq only after the send had time to deliver.
        clock.advance(minutes=10)
        await adapter.drain()
        assert linq.log[-1] == ("delete", attachment)
        assert rows("SELECT * FROM imessage_attachment_trash") == []
        await adapter.drain()
        assert linq.steps().count("delete") == 1
        # A replay of the turn changes nothing.
        await main.project("root", "t-" + event, [], "t-" + event)
        return path, attachment

    path, attachment = asyncio.run(within(check()))
    logged = caplog.text
    for value in (*SECRETS, path, "shot.png", SIGNATURE, UPLOAD_HOST, attachment):
        assert value not in logged


def test_a_restart_between_upload_and_send_sends_without_a_second_upload(
    artifacts,
):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        value = await attach(service, artifact_id=media_artifact(artifacts))
        await project(main, event, (("r1", "done"),), (attach_call(1, 1, value),))
        linq.media_fail = [500, 500, 500]  # the send fails after the upload held
        await drain(adapter, clock)
        assert linq.steps() == ["text", "create", "put"]
        assert rows("SELECT phase FROM imessage_media") == [{"phase": "uploaded"}]
        # A new process holds no upload in memory: it only sends.
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        clock.advance(minutes=5)
        await restarted.poll()
        await drain(restarted, clock)
        assert linq.steps() == ["text", "create", "put", "media"]
        assert await main.next_outbound("imessage") is None

    asyncio.run(within(check()))


def media_artifact(artifacts):
    return media.upload("shot.png", "image/png", PNG)["id"]


def test_an_expired_upload_is_created_again_and_the_unsent_one_deleted(artifacts):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        value = await attach(service, artifact_id=media_artifact(artifacts))
        await project(main, event, (("r1", "done"),), (attach_call(1, 0, value),))
        linq.put_fail = [500]
        await drain(adapter, clock, times=1)
        first = linq.log[0][1]
        assert linq.steps() == ["create"]
        clock.advance(minutes=16)  # past the presigned URL and the backoff
        await drain(adapter, clock)
        second = linq.log[2][1]
        assert first != second
        assert linq.steps() == ["create", "delete", "create", "put", "media", "text"]
        assert linq.log[1] == ("delete", first) and linq.log[4] == ("media", second)

    asyncio.run(within(check()))


def test_a_refused_upload_url_is_created_again_before_it_expires(artifacts):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        value = await attach(service, artifact_id=media_artifact(artifacts))
        await project(main, event, (("r1", "done"),), (attach_call(1, 0, value),))
        linq.put_fail = [403]
        await drain(adapter, clock, times=1)
        first = linq.log[0][1]
        clock.advance(minutes=1)  # past the backoff, long before the URL expires
        await drain(adapter, clock)
        assert linq.steps() == ["create", "delete", "create", "put", "media", "text"]
        assert linq.log[1] == ("delete", first) and linq.log[2][1] != first

    asyncio.run(within(check()))


def test_a_web_turn_shows_the_file_and_sends_nothing_to_linq(artifacts):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        item = await main.enqueue(web_event("w"))
        await running(main, item.id)
        value = await attach(service, artifact_id=media_artifact(artifacts))
        await project(main, item.id, (("r1", "here"),), (attach_call(1, 1, value),))
        assert rows("SELECT * FROM main_thread_outbound") == []
        shown = rows(
            """SELECT m.text,a.artifact_id FROM messages m
            JOIN message_attachment a ON a.message_id=m.id"""
        )
        assert shown == [{"text": "attached shot.png", "artifact_id": "art0"}]
        await drain(adapter, clock)
        assert linq.log == [] and linq.posts == []

    asyncio.run(within(check()))


def test_an_attach_whose_result_was_lost_follows_the_last_reply(artifacts):
    async def check():
        main, service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        value = await attach(service, artifact_id=media_artifact(artifacts))
        lost = attach_call(1, 0, value)
        lost = Call(0, "attach-1", "nm__nm_write", lost.arguments, False, "error", None)
        await project(main, event, (("r1", "a"), ("r2", "b")), (lost,))
        outbound = rows("SELECT payload FROM main_thread_outbound ORDER BY seq")
        assert [o["payload"] for o in outbound] == ["a", "b", "attached shot.png"]

    asyncio.run(within(check()))


def test_a_file_that_keeps_failing_is_dropped_and_the_next_reply_goes_out(artifacts):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        value = await attach(service, artifact_id=media_artifact(artifacts))
        await project(main, event, (("r1", "after"),), (attach_call(1, 0, value),))
        linq.put_down = True
        for _ in range(12):  # each pass is past the chat backoff (at most 5 min)
            await drain(adapter, clock, times=1)
            clock.advance(minutes=6)
        assert ("text", "after") in linq.log, "a failing file blocks the outbox"
        assert "media" not in linq.steps()
        assert notices() == ["imessage delivery failed: attached shot.png"]
        assert await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM imessage_media") == []
        # Every attachment created for it is deleted from Linq.
        clock.advance(minutes=10)
        await drain(adapter, clock, times=2)
        created = {entry[1] for entry in linq.log if entry[0] == "create"}
        deleted = {entry[1] for entry in linq.log if entry[0] == "delete"}
        assert created and created == deleted
        assert rows("SELECT * FROM imessage_attachment_trash") == []

    asyncio.run(within(check()))


def test_a_failed_file_is_sent_once_more_while_linq_holds_it(artifacts):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        value = await attach(service, artifact_id=media_artifact(artifacts))
        await project(main, event, (), (attach_call(1, 0, value),))
        await drain(adapter, clock)
        assert linq.steps().count("media") == 1
        linq.status[CHAT] = "failed"  # MediaLinq answers every media send with CHAT
        clock.advance(minutes=1)
        await adapter.poll()
        await drain(adapter, clock)
        # The same attachment again, under a new key; the upload is not repeated.
        assert linq.steps().count("media") == 2 and linq.steps().count("put") == 1
        assert notices() == []
        clock.advance(minutes=1)
        await adapter.poll()  # failed again: noted once, never a third send
        await drain(adapter, clock)
        assert linq.steps().count("media") == 2
        assert notices() == ["imessage delivery failed: attached shot.png"]
        # The retry keeps the file for its own DELETE_AFTER_SEND, then deletes it.
        clock.advance(minutes=10)
        await drain(adapter, clock, times=2)
        assert linq.steps().count("delete") == 1

    asyncio.run(within(check()))


def test_a_failed_file_linq_no_longer_holds_is_noted_without_a_retry(artifacts):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        value = await attach(service, artifact_id=media_artifact(artifacts))
        await project(main, event, (), (attach_call(1, 0, value),))
        await drain(adapter, clock)
        clock.advance(minutes=11)
        await drain(adapter, clock, times=1)  # the attachment is deleted from Linq
        assert linq.steps().count("delete") == 1
        linq.status[CHAT] = "failed"
        await adapter.poll()
        await drain(adapter, clock)
        assert linq.steps().count("media") == 1
        assert notices() == ["imessage delivery failed: attached shot.png"]

    asyncio.run(within(check()))
