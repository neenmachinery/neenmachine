"""Google in activity (NM-305 S13): the Calendar channel check on the webhook
listener, and the Gmail history poll, against stand-ins (no live Google)."""

import asyncio
import json
import socket
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

from nm_core import google_api
from nm_core.db import connect
from nm_core.webhook_listener import Listener
from nm_svc_activity import calendar, gmail, runner, store

TOKEN = "channel-token-" + "7" * 30


def _post(port, headers):
    head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        conn.sendall(
            f"POST /webhooks/google HTTP/1.1\r\nHost: x\r\n{head}"
            "Content-Length: 0\r\n\r\n".encode()
        )
        reply = b""
        while chunk := conn.recv(4096):
            reply += chunk
    return int(reply.split(b" ")[1])


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_channel_notifications_are_checked_before_they_wake(monkeypatch):
    # The listener is a loopback test target: undo the live-connection block.
    monkeypatch.delattr(socket.socket, "connect")
    woken, refreshed, compared = [], [], []
    real_compare = calendar.hmac.compare_digest

    def compare(left, right):
        compared.append(True)
        return real_compare(left, right)

    monkeypatch.setattr(calendar.hmac, "compare_digest", compare)
    channels = calendar.Channels(
        lambda account, cal: woken.append((account, cal)),
        lambda: refreshed.append(True),
    )
    port = _free_port()

    def headers(channel="ch-1", token=TOKEN, number="1", state="exists"):
        return {
            "X-Goog-Channel-ID": channel,
            "X-Goog-Channel-Token": token,
            "X-Goog-Message-Number": number,
            "X-Goog-Resource-State": state,
            "X-Goog-Resource-ID": "res-1",
        }

    async def scenario():
        listener = Listener("activity", [channels.route()])
        server = await listener.serve("127.0.0.1", port)
        try:
            send = lambda **kw: asyncio.to_thread(_post, port, headers(**kw))
            # No channel exists yet: the path has no secret, like an unset one.
            assert await send() == 401
            channels.replace(
                [
                    {
                        "channel": "ch-1",
                        "current": TOKEN,
                        "account": "sam@example.invalid",
                        "calendar": "primary",
                    }
                ]
            )
            statuses = [
                await asyncio.to_thread(_post, port, {}),
                await send(channel="ch-unknown"),
                await send(token="x" + TOKEN[1:]),
                await send(number="1", state="sync"),
                await send(number="2"),
                await send(number="2"),
                await send(number="1"),
                await send(number="3"),
            ]
            return statuses, listener.counts()
        finally:
            server.close()
            await server.wait_closed()

    statuses, counts = asyncio.run(scenario())
    assert statuses == [401, 404, 401, 200, 200, 200, 200, 200]
    assert counts == {
        "accepted": 2,
        "ignored": 1,
        "not_found": 1,
        "replayed": 2,
        "unauthorized": 3,
    }
    # Only the two fresh notifications woke a read; the replays did not.
    assert woken == [("sam@example.invalid", "primary")] * 2
    assert refreshed == [True]  # the unknown channel asked for fresh tokens
    assert compared  # the token check is the constant-time compare


class StandInGmail:
    def __init__(self):
        self.calls = []
        self.history_gone = False

    def __call__(self, method, url, headers, body):
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        path = parts.path.removeprefix("/gmail/v1/users/me")
        self.calls.append((path, query))
        assert headers["Authorization"] == "Bearer gmail-token"
        if path == "/history":
            if self.history_gone:
                return 404, b'{"error": {"code": 404}}'
            assert query["startHistoryId"] == ["100"]
            return 200, json.dumps(
                {
                    "history": [
                        {
                            "id": "110",
                            "messagesAdded": [
                                {"message": {"id": "m1", "threadId": "t1"}},
                                {"message": {"id": "draft1", "threadId": "t9"}},
                            ],
                            "labelsAdded": [
                                {
                                    "message": {"id": "m0", "threadId": "t0"},
                                    "labelIds": ["STARRED"],
                                }
                            ],
                        }
                    ],
                    "historyId": "120",
                }
            ).encode()
        if path == "/profile":
            return 200, b'{"historyId": "500"}'
        if path == "/messages":
            return 200, b'{"messages": [{"id": "m1"}, {"id": "m3"}]}'
        message_id = path.rsplit("/", 1)[1]
        labels = ["DRAFT"] if message_id.startswith("draft") else ["INBOX", "UNREAD"]
        return 200, json.dumps(
            {
                "id": message_id,
                "threadId": "t1",
                "labelIds": labels,
                "snippet": f"hello from {message_id}",
                "internalDate": "1767225600000",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Ada <ada@example.invalid>"},
                        {"name": "Subject", "value": f"subject {message_id}"},
                    ]
                },
            }
        ).encode()


def _rows():
    with closing(connect("activity")) as db:
        return [
            (row["kind"], row["external_id"], json.loads(row["extra"]))
            for row in db.execute("SELECT * FROM events ORDER BY id")
        ]


def test_gmail_resumes_from_history_and_falls_back_to_a_full_sync(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    fake = StandInGmail()
    monkeypatch.setattr(google_api, "send", fake)
    monkeypatch.setattr(gmail, "_token", lambda account: "gmail-token")
    account = "sam@example.invalid"
    row = f"email:{account}"
    runner._ensure_source_row(row)
    with closing(connect("activity")) as db, db:
        db.execute("UPDATE source_state SET cursor = '100' WHERE name = ?", (row,))

    runner.run_poll(row, gmail.poll(account))
    rows = _rows()
    assert [(kind, external) for kind, external, _ in rows] == [
        ("email_received", f"gmail:{account}:m1"),
        ("label_changed", f"gmail:{account}:labels:110:m0"),
    ]
    received = rows[0][2]
    assert received["subject"] == "subject m1" and received["from"].startswith("Ada")
    assert received["labels"] == "INBOX,UNREAD" and received["sent"] is False
    assert rows[1][2]["added"] == "STARRED"
    with closing(connect("activity")) as db:
        cursor = db.execute(
            "SELECT cursor FROM source_state WHERE name = ?", (row,)
        ).fetchone()[0]
    assert cursor == "120"

    # Gmail no longer has the history id: a full sync from the profile, with no
    # second row for a message already stored.
    fake.history_gone = True
    runner.run_poll(row, gmail.poll(account))
    assert [external for _, external, _ in _rows()][2:] == [f"gmail:{account}:m3"]
    with closing(connect("activity")) as db:
        cursor = db.execute(
            "SELECT cursor FROM source_state WHERE name = ?", (row,)
        ).fetchone()[0]
    assert cursor == "500"
    assert "gmail-token" not in json.dumps(_rows())


def test_calendar_reads_from_its_sync_token_and_starts_over_on_410(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    account = "sam@example.invalid"
    state = {"expired": False, "seen": []}

    def send(method, url, headers, body):
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        state["seen"].append(query.get("syncToken", [None])[0])
        if parts.path.endswith("/calendarList"):
            return 200, b'{"items": [{"id": "primary"}]}'
        if "syncToken" not in query:  # the first read: only the token
            return (
                200,
                b'{"items": [{"id": "old", "updated": "2020-01-01T00:00:00Z"}], "nextSyncToken": "s1"}',
            )
        if state["expired"]:
            return 410, b'{"error": {"code": 410}}'
        item = {
            "id": "ev1",
            "status": "confirmed",
            "summary": "standup",
            "updated": "2026-12-30T10:00:00.000Z",
            "start": {"dateTime": "2026-12-31T09:00:00Z"},
            "end": {"dateTime": "2026-12-31T09:15:00Z"},
        }
        return 200, json.dumps({"items": [item], "nextSyncToken": "s2"}).encode()

    monkeypatch.setattr(google_api, "send", send)
    monkeypatch.setattr(calendar, "_token", lambda account: "cal-token")
    row = f"calendar:{account}"
    runner._ensure_source_row(row)
    runner.run_poll(row, calendar.sync(account, None))
    assert _rows() == []  # the first read stores nothing
    runner.run_poll(row, calendar.sync(account, {"primary"}))
    [(kind, external, extra)] = _rows()
    assert kind == "event_changed"
    assert external == f"gcal:{account}:primary:ev1:2026-12-30T10:00:00.000Z"
    assert extra["start"] == "2026-12-31T09:00:00Z" and extra["summary"] == "standup"
    state["expired"] = True
    runner.run_poll(row, calendar.sync(account, {"primary"}))
    with closing(connect("activity")) as db:
        cursor = db.execute(
            "SELECT cursor FROM source_state WHERE name = ?", (row,)
        ).fetchone()[0]
    assert json.loads(cursor) == {"primary": "s1"}
    assert state["seen"][-2:] == ["s2", None]


def test_one_calendar_google_refuses_is_skipped_and_keeps_its_token(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    account = "sam@example.invalid"

    def send(method, url, headers, body):
        parts = urlsplit(url)
        if parts.path.endswith("/calendarList"):
            return 200, b'{"items": [{"id": "broken"}, {"id": "primary"}]}'
        if "/calendars/broken/" in parts.path:
            return 403, b'{"error": {"code": 403}}'
        item = {"id": "ev1", "updated": "2026-12-30T10:00:00.000Z", "summary": "x"}
        return 200, json.dumps({"items": [item], "nextSyncToken": "p2"}).encode()

    monkeypatch.setattr(google_api, "send", send)
    monkeypatch.setattr(calendar, "_token", lambda account: "cal-token")
    row = f"calendar:{account}"
    runner._ensure_source_row(row)
    with closing(connect("activity")) as db, db:
        cursor = json.dumps({"broken": "b1", "primary": "p1"})
        db.execute("UPDATE source_state SET cursor = ? WHERE name = ?", (cursor, row))
    runner.run_poll(row, calendar.sync(account, None))
    with closing(connect("activity")) as db:
        state = db.execute(
            "SELECT cursor, status FROM source_state WHERE name = ?", (row,)
        ).fetchone()
    assert state[1] == "ok"
    assert json.loads(state[0]) == {"broken": "b1", "primary": "p2"}
    assert [external for _, external, _ in _rows()] == [
        f"gcal:{account}:primary:ev1:2026-12-30T10:00:00.000Z"
    ]


def test_poll_only_calendars_are_read_every_minute_while_push_works():
    account = runner._Account("sam@example.invalid", "con_1", True, frozenset({"hol"}))
    due: dict = {}
    assert runner._calendars_due(account, None, due, 0.0) == (True, None)
    assert runner._calendars_due(account, None, due, 30.0) == (False, set())
    assert runner._calendars_due(account, {"primary"}, due, 30.0) == (
        True,
        {"primary"},
    )
    assert runner._calendars_due(account, None, due, 61.0) == (True, {"hol"})
    assert runner._calendars_due(account, None, due, 301.0) == (True, None)
    refused = runner._Account("sam@example.invalid", "con_1", False, frozenset())
    due = {}
    runner._calendars_due(refused, None, due, 0.0)
    assert runner._calendars_due(refused, None, due, 61.0) == (True, None)
