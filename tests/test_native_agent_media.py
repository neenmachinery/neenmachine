"""message() attachments (NM-262): path checks, the transcript order, and the
Linq pre-upload."""

import asyncio
import json
import logging
import os
from datetime import timedelta
from types import SimpleNamespace

import pytest
from nm_svc_agent import media, message_tool
from nm_svc_agent.imessage import DELETE_AFTER_SEND, IMessageAdapter
from nm_svc_agent.main_service import _recent
from nm_svc_agent.main_thread import ReplayTurn
from nm_svc_agent.registry import RegistryError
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
    """FakeLinq plus attachments: create, the presigned PUT, multipart sends, delete."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.log = []  # ("create", id, metadata), ("put", id, bytes), ("send", id), ...
        self.put_fail = []  # statuses for the next PUTs
        self.put_down = set()  # filenames whose PUTs always fail
        self.filenames = {}
        self.uploaded = set()
        self.put_attempts = []
        self.post_fail = []
        self.post_attempts = []
        self.physical = {}  # provider message id -> ordered parts

    def __call__(self, method, target, body, headers, deadline=None, host=None):
        path = target.split("?")[0]
        if host is not None:
            assert (method, host) == ("PUT", UPLOAD_HOST)
            assert "Authorization" not in headers and SIGNATURE in target
            assert headers == {"Content-Type": "image/png", "Content-Length": "72"}
            attachment = path.rsplit("/", 1)[-1]
            self.put_attempts.append(attachment)
            if self.filenames[attachment] in self.put_down:
                raise OSError("unreachable")
            if self.put_fail:
                return self.put_fail.pop(0), {}, b""
            self.uploaded.add(attachment)
            self.log.append(("put", attachment, body))
            return 200, {}, b""
        path = path.removeprefix("/api/partner/v3")
        if method == "POST" and path == "/attachments":
            sent = json.loads(body)
            id = f"a77ac400-1111-4222-8333-{len(self.log):012d}"
            self.log.append(("create", id, sent))
            self.filenames[id] = sent["filename"]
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
            attachment = path.rsplit("/", 1)[-1]
            self.uploaded.discard(attachment)
            self.log.append(("delete", attachment))
            return 204, {}, b""
        if method == "POST" and path.endswith("/messages"):
            assert path == f"/chats/{CHAT}/messages"
            sent = json.loads(body)["message"]
            self.post_attempts.append(body)
            if self.post_fail:
                return self.post_fail.pop(0), {}, b"{}"
            response = super().__call__(method, target, body, headers, deadline)
            id = self.ids[sent["idempotency_key"]]
            if id not in self.physical:
                assert all(
                    part["attachment_id"] in self.uploaded
                    for part in sent["parts"]
                    if part["type"] == "media"
                )
                self.physical[id] = sent["parts"]
                self.log.append(("send", id))
            return response
        return super().__call__(method, target, body, headers, deadline)

    def steps(self):
        return [entry[0] for entry in self.log]


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    """message() runs only while the iMessage channel is on."""
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")


def message_call(n, replies_before, value):
    """The zeta history of one message call and its MCP result."""
    result = {"content": json.dumps({"ok": True, "receipt": value})}
    return Call(
        replies_before,
        f"message-{n}",
        "nm__message",
        {"text": "x"},
        False,
        "done",
        result,
    )


def runner_for_writes(service):
    """The service's runner, bound as if the root's MCP binding were live."""
    runner = service.runner
    runner._client = SimpleNamespace(reader=SimpleNamespace(done=lambda: False))
    runner.tools = SimpleNamespace(valid=lambda headers: True)
    return runner


async def send(service, text="here", **file):
    """One message() call from the bound root, with at most one file."""
    arguments = {"text": text} | ({"attachments": [file]} if file else {})
    validated = message_tool.prepare(arguments)
    return await runner_for_writes(service)._mutate(validated, ["h"])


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


async def release(main, adapter, linq, event, *calls, replies=(), steps=None):
    """Confirm a running turn has no network effect, then project its reply."""
    await adapter.drain()
    assert linq.log == linq.put_attempts == linq.post_attempts == []
    assert await main.next_outbound("imessage") is None
    assert rows("SELECT * FROM main_thread_reply_releases") == []
    assert rows("SELECT * FROM imessage_release_media") == []
    assert rows("SELECT reason FROM main_thread_terminals") == []
    assert rows("SELECT message_id,head_id FROM main_thread_message_holds") == [
        {"message_id": call["id"], "head_id": event} for call in calls
    ]
    if steps is None:
        steps = tuple(message_call(n, 0, call) for n, call in enumerate(calls, 1))
    await project(main, event, replies, steps)
    assert rows("SELECT event_id,reason FROM main_thread_terminals") == [
        {"event_id": event, "reason": "completed"}
    ]
    (reply,) = rows("SELECT * FROM main_thread_reply_releases")
    assert reply["head_id"] == event and reply["released_at"]
    assert (await main.next_outbound("imessage")).release_id == reply["id"]
    assert_source_ack(reply["id"], len(calls), sum(c["attachments"] for c in calls))
    return reply["id"]


def assert_source_ack(release_id, messages, media_count, *, sent=False):
    (reply,) = rows("SELECT id,outcome,acknowledged_at FROM main_thread_reply_releases")
    assert reply["id"] == release_id
    assert reply["outcome"] == ("sent" if sent else None)
    ack = reply["acknowledged_at"]
    assert bool(ack) is sent
    for table, count in (
        ("main_thread_messages", messages),
        ("main_thread_message_media", media_count),
    ):
        assert (
            rows(f"SELECT acknowledged_at FROM {table}")
            == [{"acknowledged_at": ack}] * count
        )


def assert_physical(linq, *messages):
    assert list(linq.physical.values()) == [
        [{"type": "text", "value": text}]
        + [{"type": "media", "attachment_id": id} for id in ids]
        for text, *ids in messages
    ]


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
        with pytest.raises(RegistryError):
            message_tool.prepare({"text": "x", "attachments": [params]})
    assert media.outbound_name("../../a b/My Shot (1).PNG") == "My_Shot_1.png"
    assert media.outbound_name("..png") == "attachment.png"


# the attach and the turn


def test_a_message_while_imessage_is_off_is_refused_and_audited(artifacts, monkeypatch):
    async def check():
        _main, service, *_ = await setup()
        monkeypatch.delenv("NM_AGENT_IMESSAGE_ENABLED")
        (workspace() / "shot.png").write_bytes(PNG)
        value = await send(service, path="shot.png")
        assert value == {"error": "imessage_disabled"}
        assert artifacts == {} and rows("SELECT * FROM main_thread_messages") == []
        audit = rows("SELECT type,tool,summary,result FROM audit_events ORDER BY rowid")
        assert audit == [
            {
                "type": "dispatched",
                "tool": "message",
                "summary": "Text the operator (message)",
                "result": None,
            },
            {
                "type": "result",
                "tool": "message",
                "summary": "Action finished",
                "result": "failed",
            },
        ]

    asyncio.run(within(check()))


def test_a_message_file_is_one_artifact_in_one_multipart_reply(artifacts, caplog):
    caplog.set_level(logging.DEBUG)

    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        path = str(workspace() / "shot.png")
        (workspace() / "shot.png").write_bytes(PNG)
        value = await send(service, "here", path=path)
        assert value == {"id": value["id"], "attachments": 1}
        assert list(artifacts) == ["art0"]
        assert rows(
            "SELECT artifact_id,name,mime,size FROM main_thread_message_media"
        ) == [
            {"artifact_id": "art0", "name": "shot.png", "mime": "image/png", "size": 72}
        ]
        audit = rows("SELECT summary,result FROM audit_events ORDER BY rowid")
        assert [a["result"] for a in audit] == [None, "done"]
        assert not any(path in a["summary"] for a in audit)
        steps = (message_call(1, 1, value),)
        release_id = await release(
            main,
            adapter,
            linq,
            event,
            value,
            replies=(("r1", "before"), ("r2", "after")),
            steps=steps,
        )
        assert not rows("SELECT * FROM main_thread_outbound")
        messages, _ = await main._db(lambda db: _recent(db, main.conversation_id))
        shown = [m for m in messages if m["role"] == "assistant"]
        # The message and its file where the call ran; replies stay web-only.
        assert [(m["text"], m["state"]) for m in shown] == [
            ("before", None),
            ("here", "sent"),
            ("attached shot.png", "sent"),
            ("after", None),
        ]
        assert shown[2]["attachment"] == {
            "artifact_id": "art0",
            "name": "shot.png",
            "mime": "image/png",
            "size": len(PNG),
        }
        assert "attachment" not in shown[1]
        await drain(adapter, clock)
        attachment = linq.log[0][1]
        assert linq.steps() == ["create", "put", "send"]
        assert_physical(linq, ("here", attachment))
        assert len(linq.post_attempts) == 1
        assert_source_ack(release_id, 1, 1, sent=True)
        assert linq.log[0][2] == {
            "filename": "shot.png",
            "content_type": "image/png",
            "size_bytes": len(PNG),
        }
        assert linq.log[1][1:] == (attachment, PNG)
        assert await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM imessage_release_media") == []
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
        await adapter.drain()
        assert_physical(linq, ("here", attachment))
        assert_source_ack(release_id, 1, 1, sent=True)
        return path, attachment

    path, attachment = asyncio.run(within(check()))
    logged = caplog.text
    for value in (*SECRETS, path, "shot.png", SIGNATURE, UPLOAD_HOST, attachment):
        assert value not in logged


def media_artifact(name="shot.png"):
    return media.upload(name, "image/png", PNG)["id"]


def test_a_restart_between_upload_and_send_sends_without_a_second_upload(artifacts):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        call = await send(service, "done", artifact_id=media_artifact())
        release_id = await release(main, adapter, linq, event, call)
        linq.post_fail = [500] * 3
        await adapter.drain()
        assert linq.steps() == ["create", "put"]
        attachment = linq.log[0][1]
        assert rows(
            "SELECT release_id,phase,attachment_id FROM imessage_release_media"
        ) == [
            {"release_id": release_id, "phase": "uploaded", "attachment_id": attachment}
        ]
        assert_source_ack(release_id, 1, 1)
        assert_physical(linq)
        assert len(linq.post_attempts) == 3
        # A fresh adapter has no cached uploads; it sends the same body and key.
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        clock.advance(minutes=5)
        await restarted.poll()
        await drain(restarted, clock)
        assert linq.steps() == ["create", "put", "send"]
        assert linq.put_attempts == [attachment]
        assert linq.post_attempts == [linq.post_attempts[0]] * 4
        assert_physical(linq, ("done", attachment))
        assert_source_ack(release_id, 1, 1, sent=True)
        assert rows("SELECT * FROM imessage_release_media") == []
        assert await main.next_outbound("imessage") is None

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    ("put_status", "wait_minutes"),
    [(500, 16), (403, 1)],
    ids=["expired-url", "refused-url-before-expiry"],
)
def test_an_unusable_upload_url_is_replaced_and_the_unsent_one_deleted(
    artifacts, put_status, wait_minutes
):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        call = await send(service, "done", artifact_id=media_artifact())
        release_id = await release(main, adapter, linq, event, call)
        linq.put_fail = [put_status]
        await adapter.drain()
        assert linq.steps() == ["create"]
        first = linq.log[0][1]
        assert linq.put_attempts == [first]
        assert rows(
            "SELECT release_id,phase,attachment_id,failures FROM imessage_release_media"
        ) == [
            {
                "release_id": release_id,
                "phase": "created",
                "attachment_id": first,
                "failures": 1,
            }
        ]
        assert_source_ack(release_id, 1, 1)
        assert linq.post_attempts == []

        clock.advance(minutes=wait_minutes)
        await drain(adapter, clock, times=2)
        assert linq.steps() == ["create", "create", "put", "send", "delete"]
        second = linq.log[1][1]
        assert second != first
        assert linq.put_attempts == [first, second]
        assert linq.log[-1] == ("delete", first)
        assert_physical(linq, ("done", second))
        assert len(linq.post_attempts) == 1
        assert_source_ack(release_id, 1, 1, sent=True)
        assert rows("SELECT attachment_id FROM imessage_attachment_trash") == [
            {"attachment_id": second}
        ]
        assert rows("SELECT * FROM imessage_release_media") == []
        assert notices() == []

    asyncio.run(within(check()))


def test_a_message_whose_result_was_lost_follows_the_last_reply(artifacts):
    async def check():
        main, service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        await send(service, "done", artifact_id=media_artifact())
        lost = Call(0, "message-1", "nm__message", {}, False, "error", None)
        await project(main, event, (("r1", "a"), ("r2", "b")), (lost,))
        shown = rows("SELECT text FROM messages WHERE role='assistant' ORDER BY rowid")
        assert [m["text"] for m in shown] == ["a", "b", "done", "attached shot.png"]

    asyncio.run(within(check()))


@pytest.mark.parametrize("siblings", [False, True], ids=["text-only", "with-siblings"])
def test_a_file_that_keeps_failing_is_dropped_without_blocking_the_reply(
    artifacts, siblings
):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        calls = []
        if siblings:
            calls.append(
                await send(service, "before", artifact_id=media_artifact("before.png"))
            )
        calls.append(await send(service, "first", artifact_id=media_artifact()))
        calls.append(
            await send(
                service,
                "after",
                **({"artifact_id": media_artifact("after.png")} if siblings else {}),
            )
        )
        release_id = await release(main, adapter, linq, event, *calls)
        media_count = 3 if siblings else 1
        text = "before\n\nfirst\n\nafter" if siblings else "first\n\nafter"
        linq.put_down.add("shot.png")
        for failures in range(1, 8):
            await adapter.drain()
            progress = rows(
                "SELECT phase,failures FROM imessage_release_media ORDER BY rowid"
            )
            assert progress == (
                [{"phase": "uploaded", "failures": 0}] if siblings else []
            ) + [
                {"phase": "created", "failures": failures},
            ] + ([{"phase": "pending", "failures": 0}] if siblings else [])
            assert linq.post_attempts == [] and notices() == []
            clock.advance(minutes=6)  # past the chat backoff, at most 5 min

        # Pause acceptance to inspect progress and trash before release ack.
        linq.post_fail = [500] * 3
        await adapter.drain()
        assert_physical(linq)
        assert_source_ack(release_id, len(calls), media_count)
        progress = rows("SELECT * FROM imessage_release_media ORDER BY rowid")
        assert [r["phase"] for r in progress] == (
            ["uploaded", "dropped", "uploaded"] if siblings else ["dropped"]
        )
        (dropped,) = [r for r in progress if r["phase"] == "dropped"]
        assert dropped["release_id"] == release_id
        assert (
            dropped["failures"] == 8 and dropped["terminal_reason"] == "failed_attempts"
        )
        assert dropped["dropped_at"]
        assert {dropped["attachment_id"]} <= {
            r["attachment_id"]
            for r in rows("SELECT attachment_id FROM imessage_attachment_trash")
        }
        surviving = [r["attachment_id"] for r in progress if r["phase"] == "uploaded"]
        assert [linq.filenames[id] for id in surviving] == (
            ["before.png", "after.png"] if siblings else []
        )
        assert notices() == [f"imessage delivery failed: {' '.join(text.split())}"]

        clock.advance(minutes=6)
        await drain(adapter, clock)
        assert_physical(linq, (text, *surviving))
        assert len(set(linq.post_attempts)) == 1
        assert [id for kind, id, *_ in linq.log if kind == "put"] == surviving
        assert_source_ack(release_id, len(calls), media_count, sent=True)
        assert await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM imessage_release_media") == []
        clock.advance(minutes=10)
        await drain(adapter, clock, times=2)
        created = [id for kind, id, *_ in linq.log if kind == "create"]
        deleted = [id for kind, id, *_ in linq.log if kind == "delete"]
        assert sorted(created) == sorted(deleted)
        assert rows("SELECT * FROM imessage_attachment_trash") == []
        assert_physical(linq, (text, *surviving))  # no iMessage failure notice
        assert notices() == [f"imessage delivery failed: {' '.join(text.split())}"]

    asyncio.run(within(check()))


@pytest.mark.parametrize("held", [True, False], ids=["still-held", "already-deleted"])
def test_a_failed_multipart_reply_retries_once_only_while_linq_holds_its_file(
    artifacts, held
):
    async def check():
        clock = Clock()
        linq = MediaLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        event = await text_event(adapter, linq, clock)
        await running(main, event)
        call = await send(service, "x", artifact_id=media_artifact())
        release_id = await release(main, adapter, linq, event, call)
        await adapter.drain()
        assert linq.steps() == ["create", "put", "send"]
        attachment = linq.log[0][1]
        first = linq.log[-1][1]
        assert_physical(linq, ("x", attachment))
        assert_source_ack(release_id, 1, 1, sent=True)
        assert rows("SELECT * FROM imessage_release_media") == []
        tracking = (
            "SELECT outbound,message_id,attempt,attachment_id FROM imessage_delivery"
        )
        assert rows(tracking) == [
            {
                "outbound": release_id,
                "message_id": first,
                "attempt": 0,
                "attachment_id": attachment,
            }
        ]
        if not held:
            clock.advance(minutes=11)
            await adapter.drain()
            assert linq.log[-1] == ("delete", attachment)
            assert rows("SELECT * FROM imessage_attachment_trash") == []
        else:
            clock.advance(minutes=1)

        linq.status[first] = "failed"
        await adapter.poll()
        assert rows(tracking) == [
            {
                "outbound": release_id,
                "message_id": None,
                "attempt": 1,
                "attachment_id": attachment,
            }
        ]
        await adapter.drain()
        expected = [("x", attachment)]
        if held:
            expected.append(("x", attachment))
            assert_physical(linq, *expected)
            assert len(linq.posts) == 2 and linq.posts[0] != linq.posts[1]
            assert linq.put_attempts == [attachment]
            second = linq.log[-1][1]
            assert second != first
            assert rows(tracking) == [
                {
                    "outbound": release_id,
                    "message_id": second,
                    "attempt": 1,
                    "attachment_id": attachment,
                }
            ]
            assert notices() == []
            linq.status[second] = "failed"
            clock.advance(minutes=1)
            await adapter.poll()
            await adapter.drain()
            clock.advance(
                seconds=(
                    DELETE_AFTER_SEND - timedelta(minutes=1, seconds=1)
                ).total_seconds()
            )
            await adapter.drain()
            assert "delete" not in linq.steps()  # retry refreshed attachment retention
            clock.advance(seconds=1)
            await adapter.drain()
        assert rows(tracking) == []
        assert linq.steps().count("delete") == 1
        assert rows("SELECT * FROM imessage_attachment_trash") == []
        await adapter.poll()
        await adapter.drain()
        assert notices() == ["imessage delivery failed: x"]
        assert_physical(linq, *expected)
        assert len(linq.post_attempts) == len(expected)
        assert_source_ack(release_id, 1, 1, sent=True)
        assert await main.next_outbound("imessage") is None

    asyncio.run(within(check()))
