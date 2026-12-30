import asyncio
import hashlib
import hmac
import json
import socket
import time

from nm_core.webhook_listener import Listener
from nm_svc_activity import slack, store

A = slack.Workspace("TALPHA", "AAPPA", (b"secret-a",), "UME", "alpha", "Alpha")
# Workspace B's app was replaced: its previous secret still verifies for 24 h.
B = slack.Workspace(
    "TBETA", "AAPPB", (b"secret-b", b"secret-b-old"), "UME2", "beta", None
)


def _signed(secret: bytes, body: bytes, stamp: int, extra: str = "") -> bytes:
    digest = hmac.new(
        secret, b"v0:" + str(stamp).encode() + b":" + body, hashlib.sha256
    ).hexdigest()
    return (
        f"POST {slack.PATH} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n"
        f"X-Slack-Request-Timestamp: {stamp}\r\nX-Slack-Signature: v0={digest}\r\n"
        f"{extra}\r\n"
    ).encode() + body


def _callback(app_id: str, event_id: str, event: dict) -> bytes:
    return json.dumps(
        {
            "type": "event_callback",
            "team_id": "ignored",
            "api_app_id": app_id,
            "event_id": event_id,
            "event": event,
        }
    ).encode()


async def _send(port: int, raw: bytes) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(raw)
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(), 10)
    finally:
        writer.close()
    head, _, body = reply.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), body


def _rows():
    with store.closing(store.connect("activity")) as db:
        rows = db.execute("SELECT * FROM events WHERE source = 'slack' ORDER BY id")
        return [dict(row) | {"extra": json.loads(row["extra"])} for row in rows]


def test_signed_deliveries_per_workspace_and_retries(monkeypatch, tmp_path):
    monkeypatch.delattr(socket.socket, "connect")  # a loopback test target
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    now = time.time()
    route = slack.SlackRoute(fetch=lambda: [A, B], clock=lambda: now)
    route.refresh()
    listener = Listener("test", [route.route()])
    stamp = int(now)
    dm = {
        "type": "message",
        "channel": "D1",
        "channel_type": "im",
        "user": "UOTHER",
        "text": "hi <@UME> token=abcd1234secretvalue",
        "ts": "1767100000.000100",
        "event_ts": "1767100000.000100",
    }
    message = _callback("AAPPA", "Ev0001", dm)
    challenge = json.dumps({"type": "url_verification", "challenge": "ch4llenge"})

    async def check():
        server = await listener.serve("127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            # url_verification: answered only after the signature passes.
            forged = _signed(b"wrong", challenge.encode(), stamp)
            assert await _send(port, forged) == (401, b"unauthorized")
            good = _signed(b"secret-b-old", challenge.encode(), stamp)
            assert await _send(port, good) == (200, b"ch4llenge")
            # Stale and future timestamps, a bad secret, a doubled signature.
            for at in (stamp - 301, stamp + 301):
                assert (await _send(port, _signed(b"secret-a", message, at)))[0] == 401
            # B's secret on an event naming A's app: refused, nothing stored.
            assert (await _send(port, _signed(b"secret-b", message, stamp)))[0] == 401
            assert _rows() == []
            doubled = _signed(
                b"secret-a", message, stamp, "X-Slack-Signature: v0=00\r\n"
            )
            assert (await _send(port, doubled))[0] == 400
            # Each workspace's own secret; a retry of a stored event id is a no-op.
            assert (await _send(port, _signed(b"secret-a", message, stamp)))[0] == 200
            retry = _signed(b"secret-a", message, stamp, "X-Slack-Retry-Num: 1\r\n")
            assert (await _send(port, retry))[0] == 200
            reaction = _callback(
                "AAPPB",
                "Ev0002",
                {
                    "type": "reaction_added",
                    "user": "UME2",
                    "reaction": "eyes",
                    "item": {"type": "message", "channel": "C9", "ts": "1767.1"},
                    "event_ts": "1767100001.000200",
                },
            )
            assert (await _send(port, _signed(b"secret-b", reaction, stamp)))[0] == 200
        finally:
            server.close()
            server.close_clients()
            await asyncio.wait_for(server.wait_closed(), 10)

    asyncio.run(asyncio.wait_for(check(), 60))
    counts = listener.counts()
    assert counts["answered"] == 1 and counts["replayed"] == 1
    rows = {row["kind"]: row for row in _rows()}
    assert len(_rows()) == 2
    msg, react = rows["message"], rows["reaction"]
    assert "abcd1234secretvalue" not in msg["title"] and "[redacted]" in msg["title"]
    assert msg["scope"] == "Alpha"
    assert msg["url"] == "https://alpha.slack.com/archives/D1/p1767100000000100"
    assert (msg["extra"]["mention"], msg["extra"]["from_me"]) == (True, False)
    assert msg["extra"]["channel_type"] == "im"
    assert (react["extra"]["removed"], react["extra"]["user"]) == (False, "UME2")


def test_edits_and_deletes_have_their_own_ids_and_the_poll_dedupes(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    original = {"ts": "1767100000.000100", "user": "UME", "text": "draft"}
    new = slack.map_event(
        A,
        {"type": "message", "channel": "C1", "channel_type": "channel"} | original,
        "Ev1",
    )
    edit = slack.map_event(
        A,
        {
            "type": "message",
            "subtype": "message_changed",
            "channel": "C1",
            "channel_type": "channel",
            "event_ts": "1767100009.000200",
            "message": original | {"text": "final"},
        },
        "Ev2",
    )
    gone = slack.map_event(
        A,
        {
            "type": "message",
            "subtype": "message_deleted",
            "channel": "C1",
            "deleted_ts": original["ts"],
            "event_ts": "1767100010.000300",
            "previous_message": original,
        },
        "Ev3",
    )
    ids = [event.external_id for event in (*new, *edit, *gone)]
    assert ids == [
        "slack:TALPHA:C1:1767100000.000100",
        "slack:TALPHA:C1:1767100000.000100:message_changed:1767100009.000200",
        "slack:TALPHA:C1:1767100000.000100:message_deleted:1767100010.000300",
    ]
    assert new[0].extra["from_me"] is True
    assert store.record_delivery("slack:Ev1", new)
    # The poll sees the same message: same id, stored once.
    polled = slack.message(A, "C1", "channel", original)
    with (
        store.closing(store.connect("activity")) as db,
        store.transaction(db, write=True),
    ):
        store.upsert_events(db, [polled])
    assert len(_rows()) == 1


def _fake_slack(monkeypatch, channels, *, users_limited=False):
    """Slack with `channels` (no new messages); the history calls by channel."""
    read: list[str] = []

    def api(token, method, params):
        if method == "users.list":
            if users_limited:
                raise slack._RateLimited
            return {"ok": True, "members": []}
        if method == "users.conversations":
            return {"ok": True, "channels": [{"id": c, "name": c} for c in channels]}
        assert method == "conversations.history"
        read.append(params["channel"])
        return {"ok": True, "messages": [], "has_more": False}

    class Grant:
        access_token = "xoxe-test"

    monkeypatch.setattr(slack, "_api", api)
    monkeypatch.setattr(slack, "_workspaces", lambda: [("alpha", A)])
    monkeypatch.setattr(slack.accounts, "token", lambda *a, **k: Grant())
    monkeypatch.setattr(slack, "_users_due", {})
    return read


def test_the_backstop_poll_reaches_every_conversation(monkeypatch):
    # More conversations than one poll's history budget: each poll reads the ones
    # checked longest ago, so every conversation is read within a few polls.
    channels = [f"C{n:03d}" for n in range(60)]
    read = _fake_slack(monkeypatch, channels)
    cursor = None
    for _ in range(4):
        _, cursor = slack.poll(cursor)
    never = sorted(set(channels) - set(read))
    assert never == [], f"conversations never read: {never}"


def test_a_rate_limited_user_list_does_not_fail_the_poll(monkeypatch):
    read = _fake_slack(monkeypatch, ["C001"], users_limited=True)
    _, cursor = slack.poll(None)
    slack.poll(cursor)
    assert read == ["C001"]


def test_one_failing_conversation_does_not_stop_its_workspace(monkeypatch):
    # Alpha's C1 always answers with a Slack error (channel_not_found); its other
    # conversations, and workspace beta, still get read and the cursor moves on.
    ts = "1767100000.000100"

    def api(token, method, params):
        if method == "users.list":
            return {"ok": True, "members": []}
        if method == "users.conversations":
            ids = ["C1", "C2", "C3"] if token == "alpha" else ["C9"]
            return {"ok": True, "channels": [{"id": c, "name": c} for c in ids]}
        assert method == "conversations.history"
        if (token, params["channel"]) == ("alpha", "C1"):
            raise ValueError("Slack answered with an error")  # as `_api` does
        msg = {"ts": f"{float(params['oldest']) + 1:.6f}", "user": "U1", "text": "x"}
        return {"ok": True, "messages": [msg], "has_more": False}

    class Grant:
        def __init__(self, account):
            self.access_token = account

    monkeypatch.setattr(slack, "_api", api)
    monkeypatch.setattr(slack, "_workspaces", lambda: [("alpha", A), ("beta", B)])
    monkeypatch.setattr(
        slack.accounts, "token", lambda *a, account, **k: Grant(account)
    )
    monkeypatch.setattr(slack, "_users_due", {})
    clock = iter(float(ts) + n for n in range(10))
    monkeypatch.setattr(slack.time, "time", lambda: next(clock))
    _, cursor = slack.poll(None)  # first sight of every conversation
    events, cursor = slack.poll(cursor)
    read = sorted((e.scope, e.extra["channel"]) for e in events)
    assert read == [("Alpha", "C2"), ("Alpha", "C3"), ("beta", "C9")]
    alpha = json.loads(cursor)["TALPHA"]
    first, second = alpha["seen"]["C1"], alpha["checked"]["C1"]
    assert second > first, "the failing conversation is not marked checked"
    assert alpha["seen"]["C2"] == f"{float(first) + 1:.6f}"
