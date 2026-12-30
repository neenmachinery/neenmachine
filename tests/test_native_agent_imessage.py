import asyncio
import io
import json
import logging
import os
import socket
import traceback
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx2
import pytest
from nm_core.db import connect, transaction
from nm_core.webhooks import WEBHOOK_PORT_ENV
from nm_svc_agent import imessage, main_thread
from nm_svc_agent.imessage import (
    Config,
    ConfigError,
    IMessageAdapter,
    Linq,
    LinqError,
    SendDisabled,
    chunks,
    classify,
    direct_chat,
    idempotency_key,
    inbound,
    parse_time,
    plain,
    preview_link,
    utf16_units,
)
from nm_svc_agent.main_service import MainThreadService
from nm_svc_agent.main_thread import MainThread, ReplayTurn
from nm_svc_agent.webhook import SECRET_ENV
from nm_svc_agent.zeta_client import Unavailable
from test_native_agent_main_thread import bind_fixture, rows
from test_native_agent_main_thread import inbound as web_event

# Sentinels: fictional values that must never leak into logs, errors, or output.
KEY = "sk-SENTINEL-KEY-7f3a"
LINE = "+15555550100"
SENDER = "+15555550199"
CHAT = "c0ffee00-1111-4222-8333-444455556666"
MESSAGE = "feedbeef-1111-4222-8333-444455556666"
BODY = "SENTINEL-BODY-do-not-log"
SECRETS = (KEY, LINE, SENDER, "5555550100", "5555550199", CHAT, MESSAGE, BODY)
ENV = {
    "NM_AGENT_IMESSAGE_ENABLED": "true",
    "LINQ_API_KEY": KEY,
    "LINQ_FROM_NUMBER": LINE,
    "NM_AGENT_IMESSAGE_ALLOWED_SENDERS": SENDER,
}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("real network")

    monkeypatch.setattr(imessage, "HTTPSConnection", refuse)


class Fake:
    """An injected transport: answers queued responses and records every call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.sleeps = []

    def __call__(self, method, target, body, headers):
        self.calls.append((method, target, body, dict(headers)))
        if not self.responses:
            raise AssertionError("unexpected call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, payload, *rest = response
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, rest[0] if rest else {}, data

    def client(self, **kwargs):
        return Linq(config(), transport=self, sleep=self.sleeps.append, **kwargs)


def config(**changes):
    return Config.from_env({**ENV, **changes})


def handle(value, is_me, **extra):
    return (
        {"id": "a0000000-0000-4000-8000-000000000001", "handle": value}
        | ({} if is_me is None else {"is_me": is_me})
        | extra
    )


def chat(**changes):
    return {
        "id": CHAT,
        "is_group": False,
        "display_name": SENDER,
        "handles": [handle(LINE, True), handle(SENDER, False)],
    } | changes


def message(**changes):
    return {
        "id": MESSAGE,
        "chat_id": CHAT,
        "created_at": "2026-12-17T10:00:00Z",
        "is_from_me": False,
        "from_handle": handle(SENDER, False),
        "parts": [{"type": "text", "value": BODY}],
    } | changes


def error(status, code, **extra):
    detail = {"status": status, "code": code, "message": f"{SENDER} {BODY}"} | extra
    return {"success": False, "error": detail, "trace_id": "ab" * 16}


def test_config_parses_and_redacts():
    parsed = config()
    assert (parsed.enabled, parsed.line, parsed.sender) == (True, LINE, SENDER)
    assert parsed.allowlist == frozenset({SENDER})
    assert repr(parsed) == "Config(enabled=True, <redacted>)"
    assert not config(NM_AGENT_IMESSAGE_ENABLED="1").enabled
    assert not Config.from_env(
        {k: v for k, v in ENV.items() if "ENABLED" not in k}
    ).enabled
    assert config(NM_AGENT_IMESSAGE_ALLOWED_SENDERS=" (555) 555-0199 ").sender == SENDER
    assert config(NM_AGENT_IMESSAGE_ALLOWED_SENDERS="Me@Example.com").sender == (
        "me@example.com"
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LINQ_API_KEY", ""),
        ("LINQ_API_KEY", f"{KEY}\r\nX-Injected: 1"),
        ("LINQ_FROM_NUMBER", ""),
        ("LINQ_FROM_NUMBER", "me@example.com"),
        ("LINQ_FROM_NUMBER", f"{LINE}x"),
        ("NM_AGENT_IMESSAGE_ALLOWED_SENDERS", ""),
        ("NM_AGENT_IMESSAGE_ALLOWED_SENDERS", f"{SENDER},+15555550198"),
        ("NM_AGENT_IMESSAGE_ALLOWED_SENDERS", "not a number"),
        ("NM_AGENT_IMESSAGE_ALLOWED_SENDERS", LINE),
    ],
)
def test_config_refuses_without_values(name, value):
    with pytest.raises(ConfigError) as caught:
        config(**{name: value})
    assert name in str(caught.value)
    assert not value or value not in str(caught.value)
    leaks(str(caught.value))


def test_direct_chat_requires_exactly_line_and_sender():
    allow = frozenset({SENDER})
    assert direct_chat(chat(), LINE, allow) == CHAT
    left = handle("+15555550123", False, left_at="2026-12-01T00:00:00Z")
    removed = handle("+15555550124", False, status="removed")
    assert direct_chat(chat(handles=[*chat()["handles"], left, removed]), LINE, allow)
    own_without_flag = [handle(LINE, None), handle(SENDER, False)]
    assert direct_chat(chat(handles=own_without_flag), LINE, allow) == CHAT
    refused = [
        chat(is_group=True),
        chat(is_group=None),
        {k: v for k, v in chat().items() if k != "is_group"},
        chat(id=""),
        chat(id="../../v3/phone_numbers"),
        chat(handles=[*chat()["handles"], handle("+15555550123", False)]),
        chat(handles=[*chat()["handles"], handle("+15555550123", None)]),
        chat(handles=[handle(LINE, True)]),
        chat(handles=[handle("+15555550111", True), handle(SENDER, False)]),
        chat(handles=[handle(LINE, True), handle("+15555550123", False)]),
        chat(handles=[handle(LINE, True), handle(SENDER, True)]),
        chat(handles=[handle(LINE, True), handle(SENDER, False, status="left")]),
        chat(handles=[handle(LINE, True), "not a handle"]),
        chat(handles=[handle(LINE, True), handle(None, False)]),
        chat(handles=None),
        "not a chat",
        None,
    ]
    for record in refused:
        assert direct_chat(record, LINE, allow) is None, record


def test_parse_time_accepts_offsets_and_converts_to_utc():
    expected = datetime(2025, 10, 23, 18, 7, 55, 19000, tzinfo=UTC)
    assert parse_time("2025-10-23T13:07:55.019-05:00") == expected
    assert parse_time("2025-10-23T18:07:55.019Z") == expected
    assert parse_time("2025-10-23T18:07:55.019123456+00:00") == expected.replace(
        microsecond=19123
    )
    for value in (
        "2025-10-23T18:07:55",
        "2025-10-23 18:07:55Z",
        "2025-13-23T18:07:55Z",
        "1761242875",
        1761242875,
        None,
        "",
    ):
        assert parse_time(value) is None, value


def test_inbound_accepts_only_the_allowed_sender_in_the_chat():
    allow = frozenset({SENDER})
    accepted = inbound(message(created_at="2026-12-17T05:00:00-05:00"), CHAT, allow)
    assert accepted is not None
    assert (accepted.message_id, accepted.chat_id) == (MESSAGE, CHAT)
    assert accepted.created_at == datetime(2026, 12, 17, 10, tzinfo=UTC)
    assert (accepted.text, accepted.kind, accepted.sent_at) == (BODY, "text", None)
    assert repr(accepted) == "Inbound(kind=text, <redacted>)"
    legacy = {k: v for k, v in message().items() if k != "from_handle"} | {
        "from": SENDER
    }
    assert inbound(legacy, CHAT, allow) is not None
    assert inbound(message(from_handle=SENDER), CHAT, allow) is not None
    sent = inbound(message(sent_at="2026-12-17T09:00:00+01:00"), CHAT, allow)
    assert sent.sent_at == datetime(2026, 12, 17, 8, tzinfo=UTC)

    refused = [
        message(is_from_me=True),
        message(is_from_me=None),
        {k: v for k, v in message().items() if k != "is_from_me"},
        message(from_handle=handle(SENDER, True)),
        message(from_handle=handle("+15555550123", False)),
        message(from_handle=None),
        message(from_handle={"handle": 5}),
        message(id=None),
        message(id=""),
        message(id="not-a-uuid"),
        message(chat_id=None),
        message(chat_id="d0ffee00-1111-4222-8333-444455556666"),
        message(created_at=None),
        message(created_at="2026-12-17T10:00:00"),
        message(sent_at="yesterday"),
        message(parts="text"),
        message(parts=[{"type": "text", "value": 5}]),
        message(parts=[{"value": BODY}]),
        message(parts=["text"]),
        "not a message",
    ]
    for record in refused:
        assert inbound(record, CHAT, allow) is None, record


def test_inbound_kinds():
    allow = frozenset({SENDER})
    parts = [
        {"type": "text", "value": " first\r\n"},
        {"type": "media", "id": "m"},
        {"type": "text", "value": "second "},
    ]
    mixed = inbound(message(parts=parts), CHAT, allow)
    assert (mixed.text, mixed.kind) == ("first\n\nsecond", "text")
    media = [{"type": "media"}, {"type": "text", "value": "  "}]
    assert inbound(message(parts=media), CHAT, allow).kind == "attachment_only"
    empty = [{"type": "text", "value": ""}]
    assert inbound(message(parts=empty), CHAT, allow).kind == "empty"
    assert inbound(message(parts=None), CHAT, allow).kind == "empty"


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("STOP", "carrier_stop"),
        ("  QUIT \n", "carrier_stop"),
        ("UNSUBSCRIBE", "carrier_stop"),
        ("OPTOUT", "carrier_stop"),
        ("opt out", "carrier_stop"),
        ("Opt-Out", "carrier_stop"),
        ("optout", "carrier_stop"),
        ("CANCEL", "carrier_stop"),
        ("END", "carrier_stop"),
        ("stop", "conversational_stop"),
        ("Stop", "conversational_stop"),
        ("cancel", "conversational_stop"),
        ("NVM stop", "conversational_stop"),
        ("end", "text"),
        ("stop it", "text"),
        ("please STOP", "text"),
        ("hello", "text"),
    ],
)
def test_classify(text, kind):
    assert classify(text) == kind


def test_chunks_split_at_boundaries_and_never_cut_text():
    assert chunks("  ") == []
    exact = "a" * 1800
    assert chunks(exact) == [exact]
    paragraphs = "\n\n".join(["word " * 200] * 4)
    split = chunks(paragraphs)
    assert len(split) == 4 and all(c == ("word " * 200).strip() for c in split)
    assert chunks(paragraphs) == split

    sentences = "One sentence here. " * 200  # no line breaks: cut after a sentence
    split = chunks(sentences)
    assert all(c.endswith("here.") and utf16_units(c) <= 1800 for c in split)
    assert " ".join(split) == sentences.strip()

    # A URL is never cut while a word boundary exists, even early in the text.
    url = "https://example.com/" + "a" * 1780
    assert chunks("see " + url + " ok") == ["see", url, "ok"]

    hard = chunks("x" * 1801)  # one word longer than a text: the only hard cut
    assert [utf16_units(c) for c in hard] == [1800, 1]

    emoji = "\U0001f600" * 1000
    split = chunks(emoji)
    assert all(utf16_units(c) <= 1800 for c in split)
    assert "".join(split) == emoji

    huge = chunks("y " * 20000)  # no cap and no truncation notice
    assert len(huge) == 23 and all(utf16_units(c) <= 1800 for c in huge)
    assert " ".join(huge) == ("y " * 20000).strip()


@pytest.mark.parametrize(
    ("text", "cleaned"),
    [
        ("**a** [b](https://x)", "a b https://x"),
        ("## Plan\nstep one", "Plan\nstep one"),
        ("```python\nprint(1)\n```", "print(1)"),
        ("__bold__ and **more** \U0001f600", "bold and more \U0001f600"),
        ("**see https://x.y/a__b__c**.", "see https://x.y/a__b__c."),
        ("https://x.y/**a**/q and snake__case__name", None),
        (
            "[wiki](https://en.wikipedia.org/wiki/A_(b))",
            "wiki https://en.wikipedia.org/wiki/A_(b)",
        ),
        (
            "# not a heading inside: a#b, 2 ** 3, x__y",
            "not a heading inside: a#b, 2 ** 3, x__y",
        ),
        ("Keep Case. \U0001f468\u200d\U0001f469 stays", None),
    ],
)
def test_plain_strips_markdown_residue_and_keeps_urls(text, cleaned):
    assert plain(text) == (text if cleaned is None else cleaned)


def test_idempotency_key():
    key = idempotency_key("outbound-1", 0)
    assert key == idempotency_key("outbound-1", 0)
    assert (
        len({key, idempotency_key("outbound-1", 1), idempotency_key("outbound-2", 0)})
        == 3
    )
    assert "outbound-1" not in key and len(key) <= 255
    assert len(idempotency_key("o" * 5000, 7)) <= 255
    for bad in (("", 0), ("o", -1), ("o", True)):
        with pytest.raises(ValueError):
            idempotency_key(*bad)


def test_list_chats_follows_cursor_and_sends_auth():
    fake = Fake(
        (200, {"chats": [chat()], "next_cursor": "20"}),
        (
            200,
            {
                "chats": [chat(id="d0ffee00-1111-4222-8333-444455556666")],
                "next_cursor": None,
            },
        ),
    )
    records = fake.client().list_chats()
    assert [r["id"] for r in records] == [CHAT, "d0ffee00-1111-4222-8333-444455556666"]
    (m1, t1, b1, h1), (_, t2, _, _) = fake.calls
    assert (m1, b1) == ("GET", None)
    assert t1 == "/api/partner/v3/chats?from=%2B15555550100&to=%2B15555550199&limit=100"
    assert t2.endswith("&cursor=20")
    assert h1["Authorization"] == f"Bearer {KEY}"
    assert "Content-Type" not in h1


def test_list_chats_page_cap_and_cursor_loop_fail_closed():
    pages = [(200, {"chats": [], "next_cursor": str(n)}) for n in range(10)]
    fake = Fake(*pages)
    with pytest.raises(LinqError) as caught:
        fake.client().list_chats()
    assert caught.value.reason == "page_cap" and len(fake.calls) == 10
    fake = Fake(
        (200, {"chats": [], "next_cursor": "a"}),
        (200, {"chats": [], "next_cursor": "a"}),
    )
    with pytest.raises(LinqError) as caught:
        fake.client().list_chats()
    assert caught.value.reason == "malformed"


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"[]",
        {"chats": None, "next_cursor": None},
        {"chats": {"id": CHAT}, "next_cursor": None},
        {"chats": ["x"], "next_cursor": None},
        {"chats": [], "next_cursor": 20},
        {"chats": [], "next_cursor": ""},
        {"chats": [], "next_cursor": "a b"},
        {"next_cursor": None},
    ],
)
def test_malformed_chat_responses_fail_closed(payload):
    fake = Fake((200, payload))
    with pytest.raises(LinqError) as caught:
        fake.client().list_chats()
    assert caught.value.reason == "malformed"
    assert caught.value.__suppress_context__ or caught.value.__context__ is None
    assert len(fake.calls) == 1


def test_oversized_body_fails_closed():
    fake = Fake((200, b" " * (imessage.MAX_BODY_BYTES + 1)))
    with pytest.raises(LinqError) as caught:
        fake.client().list_chats()
    assert caught.value.reason == "too_large"


def stamp(minutes):
    base = datetime(2026, 12, 17, 12, tzinfo=UTC)
    return (base + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def numbered(n, minutes):
    return message(id=f"feedbeef-1111-4222-8333-{n:012d}", created_at=stamp(minutes))


def test_list_messages_pages_back_to_since_and_sorts_oldest_first():
    since = datetime(2026, 12, 17, 12, 1, tzinfo=UTC)
    fake = Fake(
        (200, {"messages": [numbered(5, 5), numbered(4, 4)], "next_cursor": "p2"}),
        (
            200,
            {
                "messages": [numbered(4, 4), numbered(3, 3), numbered(2, 2)],
                "next_cursor": "p3",
            },
        ),
        (200, {"messages": [numbered(1, 1), numbered(0, 0)], "next_cursor": "p4"}),
    )
    read = fake.client().list_messages(CHAT, since)
    assert [r["id"][-1] for r in read.records] == ["0", "1", "2", "3", "4", "5"]
    assert read.complete and read.newest_first is True
    assert len(fake.calls) == 3
    assert fake.calls[0][1] == f"/api/partner/v3/chats/{CHAT}/messages?limit=100"
    assert fake.calls[1][1].endswith("&cursor=p2")
    assert repr(read) == "Messages(count=6, complete=True)"


def test_list_messages_returns_reconciled_messages_inside_the_overlap():
    # A reconciled message can carry a created_at before the last watermark; the
    # reader returns it with its id so the adapter dedupes instead of skipping it.
    watermark = datetime(2026, 12, 17, 12, 10, tzinfo=UTC)
    late = numbered(9, 3)
    late["reconciled_at"] = stamp(11)
    fake = Fake(
        (
            200,
            {"messages": [numbered(8, 12), late, numbered(7, 10)], "next_cursor": "p2"},
        ),
        (200, {"messages": [numbered(6, -20)], "next_cursor": None}),
    )
    read = fake.client().list_messages(CHAT, watermark - imessage.POLL_OVERLAP)
    assert {r["id"][-1] for r in read.records} == {"6", "7", "8", "9"}
    assert read.complete and read.newest_first is None


def test_list_messages_end_of_history_and_page_cap():
    since = datetime(2026, 12, 17, tzinfo=UTC)
    fake = Fake((200, {"messages": [numbered(1, 1)], "next_cursor": None}))
    assert fake.client().list_messages(CHAT, since).complete
    pages = [
        (200, {"messages": [numbered(n, 100 - n)], "next_cursor": f"c{n}"})
        for n in range(imessage.MESSAGE_PAGES)
    ]
    fake = Fake(*pages)
    read = fake.client().list_messages(CHAT, since)
    assert not read.complete and len(read.records) == imessage.MESSAGE_PAGES
    assert len(fake.calls) == imessage.MESSAGE_PAGES
    for bad in (CHAT + "/x", "../chats", ""):
        with pytest.raises(ValueError):
            fake.client().list_messages(bad, since)
    with pytest.raises(ValueError):
        fake.client().list_messages(CHAT, datetime(2026, 12, 17))


def test_list_messages_malformed_fails_closed():
    since = datetime(2026, 12, 17, tzinfo=UTC)
    for payload in ({"messages": None, "next_cursor": None}, {"messages": [1]}, b"{"):
        fake = Fake((200, payload))
        with pytest.raises(LinqError):
            fake.client().list_messages(CHAT, since)


def test_send_text_body_and_result():
    sent = "e0000000-0000-4000-8000-000000000001"
    fake = Fake((200, {"chat_id": CHAT, "message": {"id": sent, "parts": []}}))
    key = idempotency_key("outbound-1", 0)
    assert fake.client().send_text(CHAT, BODY, key) == sent
    ((method, target, body, headers),) = fake.calls
    assert (method, target) == ("POST", f"/api/partner/v3/chats/{CHAT}/messages")
    assert json.loads(body) == {
        "message": {"parts": [{"type": "text", "value": BODY}], "idempotency_key": key}
    }
    assert headers["Content-Type"] == "application/json"


def test_send_link_body_and_validation():
    fake = Fake((200, {"chat_id": CHAT, "message": {"id": MESSAGE}}))
    key = idempotency_key("outbound-1", 0)
    url = "https://example.com/a?b=1"
    assert fake.client().send_link(CHAT, url, key) == MESSAGE
    ((_, _, body, _),) = fake.calls
    assert json.loads(body) == {
        "message": {"parts": [{"type": "link", "value": url}], "idempotency_key": key}
    }
    for bad in ("https://host.tail0.ts.net/x", "see https://example.com", "http://a.b"):
        with pytest.raises(ValueError):
            fake.client().send_link(CHAT, bad, key)
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    "text",
    [
        "https://example.com",
        "  https://example.com/path?q=1#frag\n",
        "https://sub.example.co.uk/x",
        "https://8.8.8.8/x",
        "https://example.com./x",
    ],
)
def test_preview_link_accepts_one_public_https_url(text):
    assert preview_link(text) == text.strip()


@pytest.mark.parametrize(
    "text",
    [
        "see https://example.com",
        "https://example.com\nhttps://example.org",
        "https://example.com and more",
        "http://example.com",
        "https://user:pw@example.com",
        "https://user@example.com",
        "https://example.com:8443/x",
        "https://example.com:443/x",
        "https://example.com:bad/x",
        "https://machine.tail0.ts.net/p/1",
        "https://machine.tail0.ts.net:10000/p/1",
        "https://localhost/x",
        "https://app.localhost/x",
        "https://printer.local/",
        "https://svc.internal/",
        "https://nas.lan/",
        "https://router.home.arpa/",
        "https://intranet/",
        "https://127.0.0.1/",
        "https://10.0.0.5/",
        "https://192.168.1.2/",
        "https://169.254.1.1/",
        "https://100.64.0.1/",
        "https://127.1/",
        "https://[::1]/",
        "https://[fe80::1]/",
        "https://[fd00::1]/",
        "https://foo.ts.net\\.example.com/",
        "https://127.0.0.1\\.example.com/",
        "https://foo.ts.net%2e/",
        "https://example.com:/",
        "https:///path",
        "https://bücher.example/",
        "https://example.com/" + "a" * 2048,
        "",
    ],
)
def test_preview_link_refuses_anything_not_one_public_url(text):
    assert preview_link(text) is None


def test_send_text_validates_before_any_call():
    fake = Fake()
    client = fake.client()
    key = idempotency_key("o", 0)
    for args in (
        ("not-a-chat", "hi", key),
        (CHAT, "", key),
        (CHAT, "a" * 10_001, key),
        (CHAT, "\U0001f600" * 5001, key),
        (CHAT, "hi", ""),
        (CHAT, "hi", "k" * 256),
        (CHAT, "hi", "bad key"),
    ):
        with pytest.raises(ValueError):
            client.send_text(*args)
    assert fake.calls == []
    assert (
        Fake((200, {"message": {"id": MESSAGE}}))
        .client()
        .send_text(CHAT, "a" * 10_000, key)
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"chat_id": "d0ffee00-1111-4222-8333-444455556666", "message": {"id": MESSAGE}},
        {"message": None},
        {"message": {"id": ""}},
        {"message": {}},
    ],
)
def test_send_text_malformed_result_fails_closed(payload):
    with pytest.raises(LinqError) as caught:
        Fake((200, payload)).client().send_text(CHAT, "hi", idempotency_key("o", 0))
    assert caught.value.reason == "malformed"


def test_retries_network_and_5xx_twice_with_backoff():
    ok = (200, {"chats": [], "next_cursor": None})
    fake = Fake(OSError("down"), (502, error(502, 3006)), ok)
    assert fake.client().list_chats() == []
    assert (len(fake.calls), fake.sleeps) == (3, [1.0, 2.0])
    fake = Fake(TimeoutError(), (500, b"oops"), (503, error(503, 4004)))
    with pytest.raises(LinqError) as caught:
        fake.client().list_chats()
    assert (caught.value.reason, caught.value.code, len(fake.calls)) == (
        "server_error",
        4004,
        3,
    )


def test_429_honors_retry_after_and_gives_up_when_too_long():
    ok = (200, {"chats": [], "next_cursor": None})
    fake = Fake((429, error(429, 1007), {"Retry-After": "7"}), ok)
    fake.client().list_chats()
    assert fake.sleeps == [7.0]
    fake = Fake((429, error(429, 1007, retry_after=4)), ok)
    fake.client().list_chats()
    assert fake.sleeps == [4.0]
    fake = Fake((429, error(429, 1007, retry_after=45)))
    with pytest.raises(LinqError) as caught:
        fake.client().list_chats()
    assert (caught.value.reason, caught.value.retry_after) == ("rate_limited", 45)
    assert (len(fake.calls), fake.sleeps) == (1, [])


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (400, 1002, "rejected"),
        (401, 2004, "unauthorized"),
        (403, 2005, "forbidden"),
        (403, 2024, "opted_out"),
        (404, 2001, "not_found"),
        (302, None, "unexpected_status"),
    ],
)
def test_other_errors_are_not_retried(status, code, reason):
    fake = Fake((status, error(status, code) if code else b""))
    with pytest.raises(LinqError) as caught:
        fake.client().send_text(CHAT, BODY, idempotency_key("o", 0))
    assert (caught.value.reason, caught.value.status, caught.value.code) == (
        reason,
        status,
        code,
    )
    assert (len(fake.calls), fake.sleeps) == (1, [])


@pytest.mark.parametrize(("status", "code"), [(409, 2009), (400, 2022)])
def test_transient_provider_codes_retry_same_send(status, code):
    fake = Fake((status, error(status, code)), (200, {"message": {"id": MESSAGE}}))
    assert fake.client().send_text(CHAT, BODY, idempotency_key("o", 0)) == MESSAGE
    assert fake.sleeps == [1] and fake.calls[0] == fake.calls[1]


def test_main_constructs_get_only_client(monkeypatch):
    def check(config, client, out):
        assert config.enabled and repr(client) == "Linq(send=disabled)"
        with pytest.raises(SendDisabled):
            client.send_text(CHAT, BODY, idempotency_key("o", 0))
        return 0

    monkeypatch.setattr(imessage, "check", check)
    assert imessage.main(["check"], environ=ENV, transport=Fake()) == 0


def test_send_retry_reuses_the_same_request():
    fake = Fake(OSError(), (500, b""), (200, {"message": {"id": MESSAGE}}))
    assert fake.client().send_text(CHAT, BODY, idempotency_key("o", 3)) == MESSAGE
    assert len({(m, t, b) for m, t, b, _ in fake.calls}) == 1


def check_responses(messages):
    return [
        (200, {"phone_numbers": [{"phone_number": LINE}]}),
        (200, {"chats": [chat(), chat(is_group=True)], "next_cursor": None}),
        (200, {"messages": messages, "next_cursor": None}),
    ]


def test_check_is_get_only_and_prints_counts():
    records = [
        message(),
        message(id="feedbeef-1111-4222-8333-000000000002", parts=[{"type": "media"}]),
        message(id="feedbeef-1111-4222-8333-000000000003", parts=[]),
        message(id="feedbeef-1111-4222-8333-000000000004", is_from_me=True),
    ]
    fake = Fake(*check_responses(records))
    out = io.StringIO()
    assert imessage.main(["check"], ENV, fake, out) == 0
    assert {call[0] for call in fake.calls} == {"GET"}
    assert all(call[2] is None for call in fake.calls)
    lines = dict(line.split(": ") for line in out.getvalue().splitlines())
    assert lines == {
        "line_on_account": "yes",
        "chats": "2",
        "direct_chats": "1",
        "messages": "4",
        "complete": "yes",
        "order": "unknown",
        "inbound_text": "1",
        "inbound_attachment_only": "1",
        "inbound_empty": "1",
        "not_inbound": "1",
    }
    leaks(out.getvalue())


def test_check_client_cannot_send():
    fake = Fake((200, {"message": {"id": MESSAGE}}))
    client = fake.client(allow_send=False)
    assert repr(client) == "Linq(send=disabled)"
    with pytest.raises(SendDisabled):
        client.send_text(CHAT, BODY, idempotency_key("o", 0))
    with pytest.raises(SendDisabled):
        client._request("POST", "send", "/chats", payload={})
    assert fake.calls == []


def test_check_fails_without_exactly_one_direct_chat_or_on_errors():
    fake = Fake(
        (200, {"phone_numbers": []}),
        (
            200,
            {
                "chats": [chat(), chat(id="d0ffee00-1111-4222-8333-444455556666")],
                "next_cursor": None,
            },
        ),
    )
    out = io.StringIO()
    assert imessage.main(["check"], ENV, fake, out) == 1
    assert (
        "line_on_account: no" in out.getvalue() and "direct_chats: 2" in out.getvalue()
    )
    fake = Fake((401, error(401, 2004)))
    out = io.StringIO()
    assert imessage.main(["check"], ENV, fake, out) == 1
    assert out.getvalue() == "error: unauthorized status=401 code=2004\n"
    out = io.StringIO()
    assert imessage.main(["check"], {**ENV, "LINQ_API_KEY": ""}, Fake(), out) == 1
    assert out.getvalue() == "error: LINQ_API_KEY is missing or invalid\n"
    assert imessage.main(["send"], ENV, Fake(), io.StringIO()) == 2


def test_no_private_value_in_logs_errors_or_output(caplog):
    caplog.set_level(logging.DEBUG, logger="nm_core")
    loud = error(500, 3006, message=f"{SENDER} {CHAT} {BODY} {KEY}")
    failures = [
        lambda c: c.list_chats(),
        lambda c: c.list_messages(CHAT, datetime(2026, 12, 17, tzinfo=UTC)),
        lambda c: c.send_text(CHAT, BODY, idempotency_key(CHAT, 0)),
    ]
    responses = [
        (500, loud),
        (403, error(403, 2024, message=f"{SENDER} opted out")),
        (200, f"{BODY} not json {KEY}".encode()),
        (200, {"chats": BODY, "messages": BODY, "next_cursor": CHAT + " x"}),
        OSError(f"{CHAT} {KEY}"),
    ]
    texts = []
    for call in failures:
        for response in responses:
            fake = Fake(response, response, response)
            with pytest.raises(LinqError) as caught:
                call(fake.client())
            texts += [str(caught.value), repr(caught.value)]
            texts += traceback.format_exception(caught.value)
    texts.append(repr(inbound(message(), CHAT, frozenset({SENDER}))))
    texts += [repr(config()), repr(Linq(config()))]
    assert caplog.records, "failures must be logged"
    leaks(caplog.text, *texts)


class Socket:
    def __init__(self, log):
        self.log = log

    def settimeout(self, value):
        self.log.append(("timeout", value))


def connection_class(opened, pieces, clock=None):
    class Response:
        status = 200

        def read1(self, limit):
            opened.append(("read1", limit))
            if clock is not None:
                clock.append(clock[-1] + 25)
            return pieces.pop(0)[:limit] if pieces else b""

        def getheaders(self):
            return [("Retry-After", "1")]

    class Connection:
        def __init__(self, host, port, *, timeout, context):
            opened.append((host, port, timeout, context.verify_mode))
            self.sock = None

        def connect(self):
            self.sock = Socket(opened)

        def request(self, method, target, *, body, headers):
            opened.append((method, target))

        def getresponse(self):
            return Response()

        def close(self):
            opened.append("closed")

    return Connection


def test_https_transport_uses_the_fixed_host_and_bounds_reads(monkeypatch):
    import ssl

    opened = []
    monkeypatch.setattr(
        imessage, "HTTPSConnection", connection_class(opened, [b"{", b"}"])
    )
    status, headers, data = imessage._https("GET", "/api/partner/v3/chats", None, {})
    assert (status, headers, data) == (200, {"retry-after": "1"}, b"{}")
    limit = imessage.TIMEOUT_SECONDS
    assert opened[0] == ("api.linqapp.com", 443, limit, ssl.CERT_REQUIRED)
    assert opened[1:] == [
        ("timeout", limit),
        ("GET", "/api/partner/v3/chats"),
        ("timeout", limit),
        ("timeout", limit),
        ("read1", imessage.READ_SIZE),
        ("timeout", limit),
        ("read1", imessage.READ_SIZE),
        ("timeout", limit),
        ("read1", imessage.READ_SIZE),
        "closed",
    ]
    # The read stops one byte past the cap, so the caller sees `too_large`.
    opened.clear()
    big = [b"x" * imessage.READ_SIZE] * 20
    monkeypatch.setattr(imessage, "HTTPSConnection", connection_class(opened, big))
    _, _, data = imessage._https("GET", "/x", None, {})
    assert len(data) == imessage.MAX_BODY_BYTES + 1


def test_an_upload_body_goes_out_in_pieces_within_the_upload_deadline(monkeypatch):
    # Each piece takes 15 s: the body takes far longer than one socket
    # operation may, but each piece is its own operation within the deadline.
    opened, clock, sent = [], [0.0], []
    base = connection_class(opened, [b"{}"])

    class Connection(base):
        def request(self, method, target, *, body, headers):
            sent.append(headers)
            for piece in body:
                sent.append(len(piece))
                clock.append(clock[-1] + 15)

    monkeypatch.setattr(imessage, "HTTPSConnection", Connection)
    body = b"x" * (3 * imessage.SEND_SIZE + 1)
    status, _, _ = imessage._https(
        "PUT",
        "/up",
        body,
        {"Content-Type": "image/png"},
        deadline=imessage.UPLOAD_SECONDS,
        clock=lambda: clock[-1],
        host="uploads.example.test",
    )
    assert status == 200
    assert sent[0] == {"Content-Type": "image/png", "Content-Length": str(len(body))}
    assert sent[1:] == [imessage.SEND_SIZE] * 3 + [1]
    timeouts = [entry[1] for entry in opened if entry[0] == "timeout"]
    assert all(value <= imessage.TIMEOUT_SECONDS for value in timeouts)
    assert clock[-1] > imessage.TIMEOUT_SECONDS


def test_https_transport_has_a_whole_request_deadline(monkeypatch):
    # A trickle of one byte per read, each 25 s apart: every read stays under the
    # per-operation timeout, but the whole request ends at the deadline.
    opened, clock = [], [0.0]
    monkeypatch.setattr(
        imessage, "HTTPSConnection", connection_class(opened, [b"{"] * 10, clock)
    )
    with pytest.raises(TimeoutError):
        imessage._https("GET", "/x", None, {}, clock=lambda: clock[-1])
    timeouts = [entry[1] for entry in opened if entry[0] == "timeout"]
    assert timeouts[-1] == imessage.REQUEST_DEADLINE - 50 and opened[-1] == "closed"
    assert all(value <= imessage.TIMEOUT_SECONDS for value in timeouts)
    # The client maps the deadline to a retried network failure.
    fake = Fake(TimeoutError(), TimeoutError(), TimeoutError())
    with pytest.raises(LinqError) as caught:
        fake.client().list_chats()
    assert caught.value.reason == "network"


def leaks(*texts):
    for text in texts:
        for secret in SECRETS:
            assert secret not in text


def test_list_messages_stops_on_the_last_record_of_a_page():
    # A reconciled record at or before `since` in the middle of a page must not
    # end the read while the page's oldest record is still newer than `since`.
    since = datetime(2026, 12, 17, 12, 5, tzinfo=UTC)
    fake = Fake(
        (
            200,
            {
                "messages": [numbered(12, 12), numbered(3, 3), numbered(10, 10)],
                "next_cursor": "p2",
            },
        ),
        (200, {"messages": [numbered(9, 9), numbered(1, 1)], "next_cursor": "p3"}),
    )
    read = fake.client().list_messages(CHAT, since)
    ids = {int(r["id"][-12:]) for r in read.records}
    assert ids == {12, 3, 10, 9, 1}, "a newer message on the next page was skipped"
    assert read.complete and len(fake.calls) == 2


def test_deeply_nested_json_fails_closed_as_malformed():
    deep = b"[" * 100_000
    for status in (200, 500):
        fake = Fake((status, deep), (status, deep), (status, deep))
        try:
            fake.client().list_chats()
        except Exception as caught:  # noqa: BLE001 - the type is the assertion
            error = caught
        assert isinstance(error, LinqError), f"escaped as {type(error).__name__}"
        assert error.reason == ("malformed" if status == 200 else "server_error")


# S5A-2: the poll adapter against a stateful fake Linq and the real service.

OTHER_CHAT = "d0ffee00-1111-4222-8333-444455556666"
ENABLED_AT = datetime(2026, 12, 17, 12, tzinfo=UTC)


def within(awaitable):
    return asyncio.wait_for(awaitable, 10)


class Clock:
    def __init__(self, at=ENABLED_AT):
        self.at = at

    def __call__(self):
        return self.at

    def advance(self, **delta):
        self.at += timedelta(**delta)


class FakeLinq:
    """A stateful Linq: one direct chat, its messages, and idempotent sends."""

    def __init__(self):
        self.chats = [chat()]
        self.messages = {CHAT: []}
        self.sent = {}  # idempotency key -> (chat, text); Linq keeps the first
        self.types = {}  # idempotency key -> part type
        self.posts = []  # every accepted POST, including idempotent repeats
        self.fail = []  # queued (status, payload) answers for the next calls
        self.actions = []  # (method, chat, leaf) of each read receipt or typing call
        self.action_errors = []  # queued exceptions or (status, payload, headers)
        self.ids = {}  # idempotency key -> the Linq message id of its send
        # Linq message id -> delivery_status (default delivered), or a
        # (status, payload) error answer for every GET of it
        self.status = {}
        self.checks = []  # the message id of each status GET

    def inbound(self, n, text=BODY, *, at, chat_id=CHAT, **changes):
        record = (
            message(
                id=f"feedbeef-1111-4222-8333-{n:012d}",
                chat_id=chat_id,
                created_at=at.isoformat().replace("+00:00", "Z"),
                parts=[{"type": "text", "value": text}],
            )
            | changes
        )
        self.messages[chat_id].append(record)
        return record["id"]

    def texts(self):
        return [text for _, text in self.sent.values()]

    def __call__(self, method, target, body, headers, deadline=None):
        if self.fail:
            status, payload = self.fail.pop(0)
            return status, {}, json.dumps(payload).encode()
        path = target.split("?")[0].removeprefix("/api/partner/v3")
        if path.endswith(("/read", "/typing")):
            assert body is None and deadline == imessage.COSMETIC_SECONDS
            _, _, chat_id, leaf = path.split("/")
            self.actions.append((method, chat_id, leaf))
            if self.action_errors:
                answer = self.action_errors.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                status, payload, headers = answer
                return status, headers, json.dumps(payload).encode()
            return 204, {}, b""
        if method == "GET" and path == "/chats":
            return (
                200,
                {},
                json.dumps({"chats": self.chats, "next_cursor": None}).encode(),
            )
        if method == "GET" and path.startswith("/messages/"):
            id = path.rsplit("/", 1)[1]
            self.checks.append(id)
            status = self.status.get(id, "delivered")
            if isinstance(status, tuple):
                return status[0], {}, json.dumps(status[1]).encode()
            return 200, {}, json.dumps({"id": id, "delivery_status": status}).encode()
        chat_id = path.split("/")[2]
        if method == "GET":
            newest = sorted(
                self.messages[chat_id], key=lambda r: r["created_at"], reverse=True
            )
            return (
                200,
                {},
                json.dumps({"messages": newest, "next_cursor": None}).encode(),
            )
        sent = json.loads(body)["message"]
        key = sent["idempotency_key"]
        self.posts.append(key)
        self.sent.setdefault(key, (chat_id, sent["parts"][0]["value"]))
        self.ids.setdefault(key, str(uuid5(NAMESPACE_URL, key)))
        self.types.setdefault(key, sent["parts"][0]["type"])
        reply = {"chat_id": chat_id, "message": {"id": self.ids[key]}}
        return 200, {}, json.dumps(reply).encode()


async def setup(linq=None, clock=None, environ=ENV):
    """A bound main thread, the real service (stub tree budget), and the adapter."""
    main = await MainThread.open()
    await bind_fixture(main)
    service = await MainThreadService.open(main, "/nonexistent/zeta.sock")
    service.runner.enqueue = main.enqueue  # admission without a zeta engine
    linq = linq or FakeLinq()
    clock = clock or Clock()
    adapter = IMessageAdapter(
        service, environ=environ, transport=linq, sleep=lambda _: None, now=clock
    )
    if environ is ENV:
        await adapter.poll()  # the first enable sets the floor
    return main, service, adapter, linq, clock


def events():
    return rows(
        "SELECT external_thread,external_message_id,text,channel,state "
        "FROM main_thread_events WHERE channel='imessage' ORDER BY seq"
    )


def test_run_is_dormant_unless_enabled_and_configured():
    async def check():
        for environ in (
            {k: v for k, v in ENV.items() if "ENABLED" not in k},
            {**ENV, "NM_AGENT_IMESSAGE_ENABLED": "1"},
            {**ENV, "LINQ_API_KEY": ""},
            {**ENV, "NM_AGENT_IMESSAGE_ALLOWED_SENDERS": f"{SENDER},+15555550198"},
        ):
            linq = FakeLinq()
            _, _, adapter, _, _ = await setup(linq, environ=environ)
            await within(adapter.run(asyncio.Event()))  # returns at once
            assert adapter.status()["state"] == "disabled"
            assert linq.posts == [] and linq.fail == []
        assert rows("SELECT name FROM sqlite_master WHERE name LIKE 'imessage%'") == []

    asyncio.run(within(check()))


def test_first_enable_does_not_replay_and_a_new_text_is_queued():
    async def check():
        _, _, adapter, linq, clock = await setup()
        linq.inbound(1, "old history", at=ENABLED_AT - timedelta(minutes=1))
        await adapter.poll()
        assert events() == []
        clock.advance(minutes=1)
        new = linq.inbound(2, "yes", at=clock())
        await adapter.poll()
        assert events() == [
            {
                "external_thread": CHAT,
                "external_message_id": new,
                "text": "yes",
                "channel": "imessage",
                "state": "queued",
            }
        ]
        # A "yes" is only text: it sent nothing.
        assert linq.sent == {}
        assert adapter.status()["state"] == "ready"
        assert adapter.status()["counts"] == {"accepted": 1}

    asyncio.run(within(check()))


def test_duplicate_poll_and_restart_create_one_event():
    async def check():
        _main, service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        await adapter.poll()
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        assert len(events()) == 1
        # Each enable updates the floor, including for an existing chat.
        assert rows("SELECT floor_at FROM imessage_sync") == rows(
            "SELECT enabled_at AS floor_at FROM imessage_state"
        )

    asyncio.run(within(check()))


def test_crash_between_admission_and_enqueue_completes_once():
    async def check():
        main, service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())

        async def crash(event):
            raise RuntimeError("process died")

        service.runner.enqueue = crash
        await adapter._guard(adapter.poll)  # the loop survives any failure
        assert events() == []
        assert adapter.status()["reason"] == "internal_error"
        service.runner.enqueue = main.enqueue
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        await restarted.poll()
        assert len(events()) == 1

    asyncio.run(within(check()))


def test_engine_unavailable_keeps_the_watermark():
    async def check():
        main, service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        first = linq.inbound(1, "first", at=clock())
        clock.advance(seconds=1)
        linq.inbound(2, "second", at=clock())
        calls = []

        async def down(event):
            calls.append(event.external_message_id)
            if event.external_message_id != first:
                raise Unavailable("engine unavailable", "engine_unavailable")
            return await main.enqueue(event)

        service.runner.enqueue = down
        await adapter.poll()
        status = adapter.status()
        assert (status["state"], status["reason"]) == ("degraded", "engine_unavailable")
        assert status["retry_at"] == (clock() + timedelta(seconds=30)).isoformat(
            timespec="microseconds"
        )
        # The watermark stops before the failed message.
        assert rows("SELECT latest_created_at FROM imessage_sync") == [
            {
                "latest_created_at": (clock() - timedelta(seconds=1)).isoformat(
                    timespec="microseconds"
                )
            }
        ]
        await adapter.poll()  # still in backoff: no call
        assert len(calls) == 2
        service.runner.enqueue = main.enqueue
        clock.advance(seconds=30)
        await adapter.poll()
        assert [e["text"] for e in events()] == ["first", "second"]
        assert adapter.status()["state"] == "ready"

    asyncio.run(within(check()))


@pytest.mark.parametrize("kind", ["limit", "too_long"])
def test_overlap_admits_pre_upgrade_notice_once(kind):
    async def check():
        main, service, adapter, linq, clock = await setup()
        clock.advance(seconds=1)
        text = "x" * 8001 if kind == "too_long" else BODY
        message_id = linq.inbound(1, text, at=clock())
        digest = adapter._digest("message", message_id)
        await main._db(
            lambda db: db.execute(
                "INSERT INTO imessage_notices VALUES (?,?,?)",
                (digest, kind, clock().isoformat() if kind == "limit" else None),
            ),
            write=True,
        )
        if kind == "limit":
            await main._db(
                lambda db: db.execute(
                    "INSERT INTO main_thread_receipts VALUES (?,?,?,?,?,?,NULL,?)",
                    (
                        "old-id",
                        "imessage",
                        CHAT,
                        message_id,
                        main.conversation_id,
                        clock().isoformat(),
                        "daily_event_limit",
                    ),
                ),
                write=True,
            )
        await adapter.poll()
        stored = rows("SELECT id,text FROM main_thread_events")
        assert [row["text"] for row in stored] == [text]
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        assert rows("SELECT id,text FROM main_thread_events") == stored
        assert linq.texts() == []
        duplicate = await main.enqueue(
            imessage.ChannelEvent(
                channel="imessage",
                external_thread=CHAT,
                external_message_id=message_id,
                sent_at=clock(),
                text="different text",
                presentation=imessage.PRESENTATION,
            )
        )
        assert duplicate.id == stored[0]["id"]
        assert rows("SELECT id,event_id,reason FROM main_thread_receipts") == [
            {"id": duplicate.id, "event_id": duplicate.id, "reason": None}
        ]

    asyncio.run(within(check()))


def test_sender_texts_beyond_old_hourly_and_daily_counts():
    async def check():
        _main, service, adapter, linq, clock = await setup()
        for n in range(31):
            clock.advance(seconds=10)
            linq.inbound(n, f"first batch {n}", at=clock())
        await adapter.poll()
        assert len(events()) == 31 and linq.texts() == []
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        clock.advance(hours=1)
        await restarted.poll()
        for n in range(31, 52):
            clock.advance(seconds=10)
            linq.inbound(n, f"second batch {n}", at=clock())
        await restarted.poll()
        assert len(events()) == 52 and linq.texts() == []

    asyncio.run(within(check()))


def test_busy_thread_queues_the_burst_silently_even_after_restart():
    async def check():
        main, service, adapter, linq, clock = await setup()
        web = await main.enqueue(web_event(1))
        assert (await main.claim_next()).id == web.id
        await main.transition(web.id, "running")
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        assert linq.texts() == []
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        for n in (2, 3):
            clock.advance(seconds=1)
            linq.inbound(n, at=clock())
        await restarted.poll()
        assert [e["state"] for e in events()] == ["queued"] * 3
        assert linq.texts() == []
        await main.transition(web.id, "completed", "completed")
        item = await main.claim_next()
        assert len(item.joined) == 2
        await reply(main, item.id, "answer")
        await restarted.drain()
        assert linq.texts() == ["answer"]

    asyncio.run(within(check()))


async def reply(
    main,
    event_id,
    text,
    session="root",
    cursor=None,
    terminal="completed",
    texted=True,
):
    delivery = rows(
        "SELECT delivery_id FROM main_thread_events WHERE id=?", (event_id,)
    )
    turn = ReplayTurn(
        f"t-{event_id}",
        terminal,
        delivery[0]["delivery_id"],
        (("r-" + event_id, text),),
    )
    if (await main.active()) is None:
        await main.claim_next()
    await main.transition(event_id, "running")
    if texted:  # The agent texts its answer with message(); a reply stays on web.
        # Model a pending pre-activation row to exercise the legacy sender.
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO main_thread_messages(id,text,event_id,created_at)
                VALUES (?,?,?,?)""",
                (f"legacy-{event_id}", text, event_id, datetime.now(UTC).isoformat()),
            )
    await main.project(session, cursor, [turn], turn.id)
    return turn.id


async def text_event(adapter, linq, clock, n=1):
    clock.advance(minutes=1)
    linq.inbound(n, at=clock())
    await adapter.poll()
    return rows("SELECT id FROM main_thread_events ORDER BY seq")[-1]["id"]


def test_outbound_parts_are_paced_and_a_lost_ack_sends_nothing_again():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        long = "word " * 500  # 2,500 units: two texts
        await reply(main, event, long)
        acked = []
        ack = main.ack_outbound

        async def lose(channel, outbound_id):
            acked.append(outbound_id)  # the ack never reaches the database

        main.ack_outbound = lose
        await adapter.drain()
        assert len(linq.posts) == 1  # the second text waits for its pace
        clock.advance(seconds=2)
        await adapter.drain()
        assert len(linq.posts) == 1
        clock.advance(seconds=1)
        await adapter.drain()
        assert linq.texts() == chunks(long) and len(acked) == 1
        main.ack_outbound = ack
        await adapter.drain()  # the stored progress: no text is sent again
        assert len(linq.posts) == 2 and await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM imessage_progress") == []
        assert adapter.status()["counts"]["outbound_sent"] == 2

    asyncio.run(within(check()))


def test_a_long_reply_is_sent_whole_in_order_paced_and_resumes_after_restart():
    async def check():
        main, service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        paragraph = "**Note** see [the page](https://example.com/p?q=1). " * 8
        long = "\n\n".join(f"{n} {paragraph}" for n in range(48))
        assert len(long) > 20_000
        await reply(main, event, long)
        expected = chunks(plain(long))
        assert len(expected) > 10 and "**" not in "".join(expected)

        async def drain_until(adapter, count):
            while len(linq.posts) < count:
                before = len(linq.posts)
                await adapter.drain()
                assert len(linq.posts) - before <= 1  # at most one text per 3 s
                clock.advance(seconds=3)

        await drain_until(adapter, 5)
        # A restart mid-sequence goes on with the sixth text.
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        await drain_until(restarted, len(expected))
        await restarted.drain()
        assert await main.next_outbound("imessage") is None
        assert len(linq.posts) == len(set(linq.posts)) == len(expected)
        assert linq.texts() == expected
        assert " ".join(" ".join(expected).split()) == " ".join(plain(long).split())
        assert "truncated" not in "".join(linq.texts())

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("https://example.com/story", "link"),
        ("read this: https://example.com/story", "text"),
        ("https://machine.tail0.ts.net/p/abc", "text"),
        ("https://127.0.0.1:8080/x", "text"),
    ],
)
def test_a_lone_public_link_reply_is_sent_as_a_link_part(text, kind):
    async def check():
        main, _service, adapter, linq, clock = await setup()
        await reply(main, await text_event(adapter, linq, clock), text)
        await adapter.drain()
        key = idempotency_key(rows("SELECT id FROM main_thread_messages")[-1]["id"], 0)
        assert linq.posts == [key] and linq.types == {key: kind}
        assert linq.texts() == [text]
        assert await main.next_outbound("imessage") is None

    asyncio.run(within(check()))


def test_a_refused_link_part_falls_back_once_to_text_across_restart(caplog):
    caplog.set_level(logging.DEBUG)
    url = "https://example.com/SENTINEL-URL"

    async def check():
        main, service, adapter, linq, clock = await setup()
        await reply(main, await text_event(adapter, linq, clock), url)
        key = idempotency_key(rows("SELECT id FROM main_thread_messages")[-1]["id"], 0)
        # Linq refuses the link part; the text fallback then fails retryably.
        linq.fail = [(400, error(400, 1004)), (401, error(401, 1001))]
        await adapter.drain()
        assert linq.posts == [] and not linq.fail
        # After a restart the link part is refused again and the fallback text
        # reuses its derived key, so Linq keeps exactly one text.
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        clock.advance(hours=1)
        await restarted.poll()
        linq.fail = [(400, error(400, 1004))]
        await restarted.drain()
        assert linq.posts == [f"{key}-text"]
        assert linq.types == {f"{key}-text": "text"} and linq.texts() == [url]
        assert restarted.status()["counts"]["link_refused"] == 1
        assert await main.next_outbound("imessage") is None
        # A lost ack replays the same keys: still one text.
        linq.fail = [(400, error(400, 1004))]
        await restarted._send(CHAT, url, key)
        assert linq.posts == [f"{key}-text"] * 2 and len(linq.sent) == 1
        assert "SENTINEL-URL" not in caplog.text and "example.com" not in caplog.text

    asyncio.run(within(check()))


def test_a_rate_limited_send_waits_for_retry_after():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        await reply(main, await text_event(adapter, linq, clock), "answer")
        linq.fail = [(429, error(429, 1007, retry_after=45))]
        await adapter.drain()
        assert linq.posts == [] and not linq.fail
        clock.advance(seconds=44)
        await adapter.drain()
        assert linq.posts == []
        clock.advance(seconds=1)
        await adapter.drain()
        assert linq.texts() == ["answer"]

    asyncio.run(within(check()))


# NM-257 A5: a failed send is retried once, then noted in the web transcript.


def notices():
    return [r["text"] for r in rows("SELECT text FROM messages WHERE role='notice'")]


def live_notices(service):
    return [
        data["text"]
        for _, kind, data in service._frames
        if kind == "message" and data["role"] == "notice"
    ]


def test_a_failed_text_is_retried_once_with_a_new_key_then_noted_once(caplog):
    caplog.set_level(logging.DEBUG, logger="nm_core")

    async def check():
        main, service, adapter, linq, clock = await setup()
        await reply(main, await text_event(adapter, linq, clock), BODY)
        await adapter.drain()
        first = linq.posts[-1]
        linq.status[linq.ids[first]] = "failed"
        clock.advance(minutes=1)
        await adapter.poll()  # a message.failed wake: GET the status
        assert linq.checks == [linq.ids[first]]
        # A restart before the retry goes out sends it once, with a new key.
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        await restarted.drain()
        assert linq.texts() == [BODY, BODY] and len(set(linq.posts)) == 2
        retry = linq.posts[-1]
        assert retry != first
        outbound = rows("SELECT id FROM main_thread_messages")[-1]["id"]
        assert retry == idempotency_key(f"retry-{outbound}", 0)
        # A lost record of the retry sends it again with the same key: Linq
        # makes no second text, and nothing reserves a third send.
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute("UPDATE imessage_delivery SET message_id=NULL")
        clock.advance(seconds=3)
        await restarted.drain()
        assert linq.posts == [first, retry, retry] and linq.texts() == [BODY, BODY]
        await restarted.drain()
        assert notices() == []
        # The retry fails too: one host notice, live and in the transcript.
        linq.status[linq.ids[retry]] = "failed"
        clock.advance(minutes=1)
        await restarted.poll()
        expected = [f"imessage delivery failed: {BODY}"]
        assert notices() == expected and live_notices(service) == expected
        for _ in range(3):
            clock.advance(minutes=2)
            await restarted.poll()
            await restarted.drain()
        assert notices() == expected and len(linq.posts) == 3
        assert rows("SELECT * FROM imessage_delivery") == []
        counts = restarted.status()["counts"]
        assert counts["delivery_failed"] == 1 and counts["delivery_noted"] == 1
        assert adapter.status()["counts"]["delivery_failed"] == 1
        assert counts["delivery_retried"] >= 1
        return json.dumps(counts), [*linq.ids.values(), *linq.posts]

    status, ids = asyncio.run(within(check()))
    leaks(status, caplog.text)
    assert "imessage delivery failed attempt=" in caplog.text
    for value in ids:  # no Linq message id or idempotency key in a log line
        assert value not in caplog.text and value not in status


def test_a_delivered_text_needs_nothing_and_checks_stay_bounded():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        turn = await reply(main, await text_event(adapter, linq, clock), "answer")
        await adapter.drain()
        clock.advance(minutes=1)
        await adapter.poll()
        assert len(linq.checks) == 1 and linq.texts() == ["answer"]
        assert rows("SELECT * FROM imessage_delivery") == []
        # A part that stays `sent` (an SMS fallback) is checked at most once a
        # minute, and only for its 30 minute window.
        event = await text_event(adapter, linq, clock, 2)
        await reply(main, event, "second", cursor=turn)
        clock.advance(seconds=3)
        await adapter.drain()
        linq.status[linq.ids[linq.posts[-1]]] = "sent"
        checks = len(linq.checks)
        for _ in range(4):
            await adapter.poll()  # wakes within the same minute
        assert len(linq.checks) == checks + 1
        for _ in range(40):
            clock.advance(minutes=1)
            await adapter.poll()
        assert len(linq.checks) - checks <= 31
        assert rows("SELECT * FROM imessage_delivery") == []
        assert notices() == [] and linq.texts() == ["answer", "second"]

    asyncio.run(within(check()))


def test_a_status_pass_makes_a_bounded_number_of_gets():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        await reply(main, event, "word " * 500 * 12)  # 12 texts
        for _ in range(12):
            await adapter.drain()
            clock.advance(seconds=3)
        assert len(linq.posts) == 12
        for key in linq.posts:
            linq.status[linq.ids[key]] = "sent"
        clock.advance(minutes=1)
        await adapter.poll()
        assert len(linq.checks) == 10

    asyncio.run(within(check()))


def test_a_part_linq_cannot_find_does_not_block_newer_checks():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        turn = await reply(main, await text_event(adapter, linq, clock), "first")
        await adapter.drain()
        first = linq.ids[linq.posts[-1]]
        linq.status[first] = (404, error(404, 2002))  # gone for good
        event = await text_event(adapter, linq, clock, 2)
        await reply(main, event, "second", cursor=turn)
        await adapter.drain()
        second = linq.ids[linq.posts[-1]]
        linq.status[second] = "failed"
        clock.advance(minutes=1)
        await adapter.poll()
        assert second in linq.checks, "the 404 part blocked the newer one"
        clock.advance(seconds=3)
        await adapter.drain()
        assert linq.texts() == ["first", "second", "second"]
        # The missing part waits its recheck time like any quiet part.
        checks = linq.checks.count(first)
        await adapter.poll()
        assert linq.checks.count(first) == checks

    asyncio.run(within(check()))


def test_a_failure_wake_checks_a_part_checked_moments_ago():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        await reply(main, await text_event(adapter, linq, clock), "answer")
        await adapter.drain()
        sent = linq.ids[linq.posts[-1]]
        linq.status[sent] = "sent"
        clock.advance(seconds=15)
        await adapter.poll()  # the wake follow-up poll: still `sent`
        linq.status[sent] = "failed"
        clock.advance(seconds=20)
        adapter.wake()
        await adapter.poll()
        assert linq.checks == [sent]  # an inbound wake keeps the recheck floor
        adapter._failed(None)
        await adapter.poll()
        assert linq.checks == [sent, sent]
        clock.advance(seconds=3)
        await adapter.drain()
        assert linq.texts() == ["answer", "answer"]

    asyncio.run(within(check()))


def test_a_refused_text_is_noted_even_when_a_restart_lost_its_ack():
    async def check():
        main, service, adapter, linq, clock = await setup()
        await reply(main, await text_event(adapter, linq, clock), "refused")
        linq.fail = [(403, error(403, 2024))]

        async def lose(channel, outbound_id):
            raise RuntimeError("stopped before the ack")

        main.ack_outbound = lose
        with pytest.raises(RuntimeError):
            await adapter.drain()
        del main.ack_outbound
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await restarted.poll()
        await restarted.drain()
        assert await main.next_outbound("imessage") is None and linq.texts() == []
        assert notices() == ["imessage delivery failed: refused"]

    asyncio.run(within(check()))


def test_every_dropped_reply_is_noted_once_on_the_web():
    async def check():
        main, service, adapter, linq, clock = await setup()
        # Linq refuses the text for good (the carrier opt-out code).
        await reply(main, await text_event(adapter, linq, clock), "refused")
        linq.fail = [(403, error(403, 2024))]
        await adapter.drain()
        await adapter.drain()
        assert await main.next_outbound("imessage") is None
        assert notices() == ["imessage delivery failed: refused"]
        assert live_notices(service) == notices()
        assert adapter.status()["counts"]["delivery_noted"] == 1

    asyncio.run(within(check()))


def test_a_long_reply_is_noted_without_its_whole_text():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        await reply(main, await text_event(adapter, linq, clock), "x " * 400)
        linq.fail = [(404, error(404, 2001))]
        await adapter.drain()
        (text,) = notices()
        assert text.startswith("imessage delivery failed: x x") and text.endswith("…")
        assert len(text) < 120

    asyncio.run(within(check()))


def test_a_wake_reply_sends_no_text():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        event = rows("SELECT id FROM main_thread_events")[0]["id"]
        cursor = await reply(main, event, "answer")
        await adapter.drain()
        assert linq.texts() == ["answer"]
        # A wake's reply stays on the web transcript: only message() texts.
        wake = ReplayTurn("w1", "completed", None, (("w-r", "late result"),))
        await main.project("root", cursor, [wake], "w1")
        await adapter.drain()
        assert linq.texts() == ["answer"]
        assert rows("SELECT text FROM messages WHERE text='late result'")

    asyncio.run(within(check()))


def test_stop_acts_only_on_its_own_thread_and_never_on_web_work():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        linq.chats.append(chat(id=OTHER_CHAT))
        linq.messages[OTHER_CHAT] = []
        web = await main.enqueue(web_event(1))
        await main.claim_next()  # web work is running
        clock.advance(minutes=1)
        linq.inbound(1, "mine", at=clock())
        linq.inbound(2, "theirs", at=clock(), chat_id=OTHER_CHAT)
        await adapter.poll()
        clock.advance(minutes=1)
        linq.inbound(3, "Stop", at=clock())
        before = list(linq.posts)
        await adapter.poll()
        await adapter.drain()
        assert linq.posts == before
        states = {e["text"]: e["state"] for e in events()}
        assert states == {"mine": "cancelled", "theirs": "queued"}
        assert (await main.active()).id == web.id
        assert not rows("SELECT * FROM main_thread_aborts")
        assert rows(
            "SELECT kind,sent_at IS NOT NULL AS sent FROM imessage_notices "
            "WHERE kind IN ('stop','nothing_running')"
        ) == [{"kind": "stop", "sent": 1}]
        # A repeated read of the stop does nothing again.
        await adapter.poll()
        assert states == {e["text"]: e["state"] for e in events()}
        # Its own running turn: an abort request from imessage.
        await main.transition(web.id, "running")
        await main.transition(web.id, "completed", "completed")
        theirs = await main.claim_next()
        clock.advance(minutes=1)
        linq.inbound(4, "stop", at=clock())  # the other chat's turn is not ours
        await adapter.poll()
        assert not rows("SELECT * FROM main_thread_aborts")
        assert linq.texts()[-1] == "nothing is running"
        linq.inbound(5, "nvm stop", at=clock(), chat_id=OTHER_CHAT)
        await adapter.poll()
        assert rows("SELECT event_id,requested_by FROM main_thread_aborts") == [
            {"event_id": theirs.id, "requested_by": "imessage"}
        ]

    asyncio.run(within(check()))


def test_web_stop_of_a_text_turn_sends_one_notice_and_no_partial_reply():
    async def check():
        main, service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        event = rows("SELECT id FROM main_thread_events")[0]["id"]
        await main.claim_next()
        assert await service.abort(event, channel="web")
        await reply(main, event, "partial", terminal="user_stop", texted=False)
        await adapter.drain()
        await adapter.drain()
        assert linq.texts() == ["stopped from web"] and len(linq.posts) == 1

    asyncio.run(within(check()))


def test_attachment_and_carrier_stop():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock(), parts=[{"type": "media", "url": "x"}])
        linq.inbound(3, "STOP", at=clock() + timedelta(seconds=2))
        await adapter.poll()
        await adapter.poll()
        assert events() == []
        assert linq.texts() == [
            "text only for now; please send it as text",
        ]
        assert rows("SELECT latest_stop_at IS NOT NULL AS stop FROM imessage_sync") == [
            {"stop": 1}
        ]
        # Under a carrier opt-out a pending reply is dropped, never texted.
        clock.advance(minutes=1)
        before = await main.enqueue(web_event(9, channel="imessage", route=CHAT))
        await reply(main, before.id, "after STOP")
        await adapter.drain()
        assert "after STOP" not in linq.texts()
        assert await main.next_outbound("imessage") is None
        assert notices() == ["imessage delivery failed: after STOP"]
        # A later normal text ends the opt-out.
        linq.inbound(4, "hello again", at=clock())
        await adapter.poll()
        assert rows("SELECT latest_stop_at FROM imessage_sync") == [
            {"latest_stop_at": None}
        ]
        assert [e["text"] for e in events()][-1] == "hello again"

    asyncio.run(within(check()))


def test_linq_failures_back_off_per_chat_and_keep_the_watermark():
    async def check():
        _main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        linq.fail = [(500, error(500, 3006))] * 3
        await adapter.poll()
        assert adapter.status()["reason"] == "linq_server_error"
        await adapter.poll()  # the adapter backs off after a list failure
        assert events() == []
        clock.advance(seconds=30)
        linq.fail = [(200, {"chats": [chat()], "next_cursor": None})] + [
            (429, error(429, 1))
        ] * 3
        await adapter.poll()
        sync = rows("SELECT retry_delay_seconds,latest_created_at FROM imessage_sync")
        assert sync == [{"retry_delay_seconds": 30, "latest_created_at": None}]
        assert adapter.status()["reason"] == "linq_rate_limited"
        clock.advance(seconds=31)
        await adapter.poll()
        assert len(events()) == 1 and adapter.status()["state"] == "ready"
        assert rows("SELECT retry_at FROM imessage_sync") == [{"retry_at": None}]

    asyncio.run(within(check()))


def test_run_polls_sends_and_stops():
    async def check():
        _main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        stop = asyncio.Event()
        task = asyncio.create_task(adapter.run(stop))
        while not events():
            await asyncio.sleep(0.01)
        stop.set()
        await within(task)
        assert adapter.status()["state"] == "disabled"

    asyncio.run(within(check()))


def test_status_logs_and_tables_carry_no_private_identifiers(caplog):
    caplog.set_level(logging.DEBUG, logger="nm_core")

    async def check():
        _main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        linq.inbound(2, "stop", at=clock() + timedelta(seconds=1))
        linq.inbound(3, at=clock() + timedelta(seconds=2), parts=[])
        await adapter.poll()
        linq.fail = [(500, error(500, 3006))] * 3
        clock.advance(minutes=5)
        await adapter.poll()
        tables = [
            json.dumps(rows(f"SELECT * FROM {name}"), default=str)
            for name in ("imessage_sync", "imessage_notices")
        ]
        return json.dumps(adapter.status()), repr(adapter), tables

    status, text, tables = asyncio.run(within(check()))
    assert caplog.records
    leaks(status, text, caplog.text, *tables)
    for value in (status, text, caplog.text, *tables):
        assert "feedbeef" not in value and "hello" not in value


def test_disable_gap_is_not_replayed_on_enable():
    async def check():
        _main, service, _adapter, linq, clock = await setup()
        environ = dict(ENV)
        del environ[imessage.ENABLED_ENV]
        disabled = IMessageAdapter(service, environ=environ, transport=linq, now=clock)
        await disabled.run(asyncio.Event())
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        linq.inbound(2, "stop", at=clock())  # would reply if the old floor were used
        clock.advance(minutes=1)
        linq.inbound(
            3, at=clock(), sent_at=(clock() - timedelta(seconds=30)).isoformat()
        )
        enabled = IMessageAdapter(service, environ=ENV, transport=linq, now=clock)
        await enabled.poll()
        await enabled.drain()
        assert events() == [] and linq.posts == []
        clock.advance(seconds=1)
        linq.inbound(4, "new", at=clock())
        await enabled.poll()
        assert [e["text"] for e in events()] == ["new"]

    asyncio.run(within(check()))


def test_future_created_at_cannot_move_watermark_past_now():
    async def check():
        _main, _service, adapter, linq, clock = await setup()
        linq.inbound(1, at=clock() + timedelta(days=1))
        await adapter.poll()
        assert (
            datetime.fromisoformat(
                rows("SELECT latest_created_at FROM imessage_sync")[0][
                    "latest_created_at"
                ]
            )
            == clock()
        )

    asyncio.run(within(check()))


def test_drain_respects_global_and_chat_backoff():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        await reply(main, rows("SELECT id FROM main_thread_events")[0]["id"], "answer")
        linq.fail = [(401, error(401, 2004))]
        await adapter.poll()
        await adapter.drain()
        assert linq.posts == []  # global backoff, even with a pending reply
        clock.advance(seconds=30)
        await adapter.drain()  # no send until chat discovery succeeds again
        assert linq.posts == []
        await adapter.poll()
        linq.fail = [(401, error(401, 2004))]
        await adapter.drain()
        assert not linq.fail
        await adapter.drain()  # per-chat backoff after the send failed
        assert linq.posts == []
        clock.advance(seconds=30)
        await adapter.drain()
        assert linq.texts() == ["answer"]

    asyncio.run(within(check()))


@pytest.fixture
def mounted_agent(monkeypatch):
    from nm_svc_agent import app as agent

    async def service_run(self, stop):
        await stop.wait()

    async def open_service(*args, **kwargs):
        thread = args[0]
        await bind_fixture(thread)
        service = await service_open(*args, **kwargs)
        service.runner.enqueue = thread.enqueue
        return service

    service_open = MainThreadService.open
    monkeypatch.setattr(MainThreadService, "open", open_service)
    monkeypatch.setattr(MainThreadService, "run", service_run)
    # Schedules and the brief catch-up must never reach the live services.
    monkeypatch.setattr(agent.automations, "_manifests", dict)
    monkeypatch.setattr(agent.Runner, "run", service_run)  # nor the activity stream
    for key in (*ENV, SECRET_ENV):
        monkeypatch.delenv(key, raising=False)
    with socket.socket() as probe:  # never the live default listener port
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setenv(WEBHOOK_PORT_ENV, str(probe.getsockname()[1]))
    return agent


def test_lifespan_does_not_construct_client_when_off_or_unconfigured(
    mounted_agent, monkeypatch
):
    def refuse(*args, **kwargs):
        pytest.fail("constructed a Linq client")

    monkeypatch.setattr(imessage, "Linq", refuse)

    async def check():
        app = mounted_agent.app
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for flag, reason in ((None, None), ("true", "config_invalid")):
                if flag:
                    monkeypatch.setenv(imessage.ENABLED_ENV, flag)
                async with app.router.lifespan_context(app):
                    await asyncio.sleep(0)
                    status = (await client.get("/agent/api/status")).json()["channels"][
                        "imessage"
                    ]
                    assert status == {
                        "state": "disabled",
                        "reason": reason,
                        "chats": 0,
                        "last_success_at": None,
                        "retry_at": None,
                        "counts": {},
                        "webhook_secret": "unset",
                        "webhook_listener": "listening",
                        "webhook_last_at": None,
                        "webhook_counts": {},
                    }
                    # The webhook listener binds even with the channel off.
                    port = int(os.environ[WEBHOOK_PORT_ENV])
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.write(
                        b"POST /webhooks/linq HTTP/1.1\r\nContent-Length: 0\r\n\r\n"
                    )
                    assert (await within(reader.read())).startswith(b"HTTP/1.1 503 ")
                    writer.close()
                    # It is not the app: the app does not serve the webhook path.
                    assert (await client.post("/webhooks/linq")).status_code == 404

    asyncio.run(within(check()))


def test_lifespan_keeps_the_api_when_the_webhook_port_is_taken(mounted_agent):
    async def check():
        app = mounted_agent.app
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", int(os.environ[WEBHOOK_PORT_ENV])))
            taken.listen()
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                assert (await client.get("/agent/healthz")).status_code == 200
                reply = await client.get("/agent/api/status")
                channel = reply.json()["channels"]["imessage"]
                assert channel["webhook_listener"] == "bind_failed"
                assert channel["state"] == "disabled"

    asyncio.run(within(check()))


def test_lifespan_reports_degraded_without_blocking_web(
    mounted_agent, monkeypatch, caplog
):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    fake = Fake((401, {"error": {"code": 2004, "message": " ".join(SECRETS)}}))
    monkeypatch.setattr(imessage, "Linq", lambda config, **kw: fake.client())

    async def check():
        app = mounted_agent.app
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            while True:
                reply = await client.get("/agent/api/status")
                channel = reply.json()["channels"]["imessage"]
                if channel["state"] == "degraded":
                    break
                await asyncio.sleep(0.01)
            leaks(reply.text, caplog.text)
            assert channel["reason"] == "linq_unauthorized" and channel["retry_at"]
            assert (await client.get("/agent/healthz")).status_code == 200
            receipt = await client.post(
                "/agent/api/main/messages",
                json={"text": "hello", "delivery_id": str(uuid4())},
                headers={"Tailscale-User-Login": "owner@example.com"},
            )
            assert receipt.status_code == 202 and receipt.json()["state"] == "accepted"
        assert len(fake.calls) == 1 and fake.calls[0][0] == "GET"

    asyncio.run(within(check()))


def test_lifespan_cancels_inflight_poll_without_retry(mounted_agent, monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    entered, release = asyncio.Event(), Event()
    calls = []
    original = Linq.close

    def close(client):
        original(client)
        release.set()

    monkeypatch.setattr(Linq, "close", close)

    async def check():
        loop = asyncio.get_running_loop()

        def transport(method, *_):
            calls.append(method)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            raise OSError("transport ended")

        monkeypatch.setattr(
            imessage, "Linq", lambda config, **kw: Linq(config, transport=transport)
        )
        app = mounted_agent.app
        try:
            async with app.router.lifespan_context(app):
                await within(entered.wait())
                assert app.state.main_thread.imessage.status()["state"] == "starting"
        finally:
            release.set()
        assert calls == ["GET"]
        assert app.state.main_thread.imessage.status()["state"] == "disabled"

    asyncio.run(within(check()))


# NM-257 S1: read receipt and typing, best effort.

READ, TYPING, TYPING_STOP = (
    ("POST", CHAT, "read"),
    ("POST", CHAT, "typing"),
    (
        "DELETE",
        CHAT,
        "typing",
    ),
)


async def cosmetics(adapter):
    """Send every waiting read receipt and typing action now."""
    await adapter._cosmetics.drain(adapter._linq)


def test_read_receipt_once_per_accepted_text_and_never_for_refused_texts():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        await adapter.poll()  # the same record again: decided once
        await cosmetics(adapter)
        assert linq.actions == [READ]
        await main.claim_next()  # first text is active, so "second" queues behind it
        # Attachment notices and a carrier stop get no
        # read receipt.
        linq.inbound(2, at=clock(), parts=[{"type": "media", "url": "x"}])
        linq.inbound(4, "STOP", at=clock() + timedelta(seconds=2))
        linq.inbound(5, "x" * 8001, at=clock() + timedelta(seconds=3))
        clock.advance(seconds=5)
        await adapter.poll()
        await cosmetics(adapter)
        assert linq.actions == [READ, READ]  # only for the queued text
        assert [e["text"] for e in events()] == [BODY, "x" * 8001]
        assert adapter.status()["counts"]["cosmetic_sent"] == 2

    asyncio.run(within(check()))


def test_typing_starts_at_dispatch_refreshes_and_stops_without_a_reply():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        web = await main.enqueue(web_event(1))
        await main.claim_next()  # web work is running
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        await adapter.typing()
        await cosmetics(adapter)
        assert linq.actions == [READ]  # queued: no typing yet
        await main.transition(web.id, "running")
        await main.transition(web.id, "completed", "completed")
        event = await main.claim_next()  # dispatched: the active turn
        await adapter.typing()
        await adapter.typing()
        await cosmetics(adapter)
        assert linq.actions == [READ, TYPING]
        clock.advance(seconds=59)
        await adapter.typing()
        await cosmetics(adapter)
        assert linq.actions == [READ, TYPING]
        clock.advance(seconds=1)
        await adapter.typing()
        await cosmetics(adapter)
        assert linq.actions == [READ, TYPING, TYPING]
        await main.transition(event.id, "running")
        await main.transition(event.id, "failed", "engine_error")
        await adapter.typing()
        await adapter.typing()
        await cosmetics(adapter)
        assert linq.actions == [READ, TYPING, TYPING, TYPING_STOP]

    asyncio.run(within(check()))


def test_a_sent_reply_needs_no_typing_stop():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        event = await main.claim_next()
        await adapter.typing()
        await cosmetics(adapter)
        assert linq.actions == [READ, TYPING]
        # The final reply ends the turn; its text clears typing on Linq's side.
        await reply(main, event.id, "answer")
        clock.advance(minutes=2)
        await adapter.drain()
        await adapter.typing()
        await cosmetics(adapter)
        assert linq.texts() == ["answer"]
        assert linq.actions == [READ, TYPING]

    asyncio.run(within(check()))


def test_a_stopped_turn_stops_typing():
    async def check():
        main, service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        await adapter.poll()
        event = await main.claim_next()
        await adapter.typing()
        await cosmetics(adapter)
        assert await service.abort(event.id, channel="web")
        await reply(main, event.id, "partial", terminal="user_stop", texted=False)
        await adapter.drain()
        await adapter.typing()
        await cosmetics(adapter)
        assert linq.texts() == ["stopped from web"]
        assert linq.actions == [READ, TYPING, TYPING_STOP]

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    "failure",
    [(500, {"error": {"code": 1}}, {}), TimeoutError(), (429, {}, {})],
    ids=["server_error", "timeout", "429_without_retry_after"],
)
def test_a_failed_cosmetic_changes_no_event_state_or_watermark(failure):
    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        linq.action_errors = [failure, failure]
        await adapter.poll()
        await main.claim_next()
        await adapter.typing()
        before = (events(), rows("SELECT * FROM imessage_sync"), adapter.status())
        await cosmetics(adapter)
        after = (events(), rows("SELECT * FROM imessage_sync"), adapter.status())
        assert linq.actions == [READ, TYPING]  # one attempt each, no retry
        assert after[:2] == before[:2]
        assert (after[2]["state"], after[2]["reason"]) == ("ready", None)
        assert after[2]["retry_at"] is None
        assert after[2]["counts"]["cosmetic_failed"] == 2
        assert "cosmetic_sent" not in after[2]["counts"]

    asyncio.run(within(check()))


def test_a_429_with_retry_after_is_tried_once_more():
    async def check():
        _main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        limited = (429, {}, {"retry-after": "0"})
        linq.action_errors = [limited, limited, limited]
        await adapter.poll()
        await cosmetics(adapter)
        assert linq.actions == [READ, READ]
        assert adapter.status()["counts"]["cosmetic_failed"] == 1
        linq.inbound(2, "again", at=clock())
        await adapter.poll()
        await cosmetics(adapter)
        assert linq.actions == [READ, READ, READ, READ]
        assert adapter.status()["counts"]["cosmetic_sent"] == 1

    asyncio.run(within(check()))


def test_the_queue_is_bounded_and_coalesces_typing_per_chat():
    async def check():
        _main, _service, adapter, linq, _clock = await setup()
        queue = adapter._cosmetics
        queue.put(CHAT, "typing")
        queue.put(CHAT, "read")
        queue.put(CHAT, "typing_stop")  # replaces the waiting start
        for n in range(imessage.COSMETIC_QUEUE):
            queue.put(f"c0ffee00-1111-4222-8333-{n:012d}", "read")
        assert adapter.status()["counts"]["cosmetic_dropped"] == 2
        await cosmetics(adapter)
        assert linq.actions[:2] == [TYPING_STOP, READ]
        assert len(linq.actions) == imessage.COSMETIC_QUEUE

    asyncio.run(within(check()))


def test_cosmetics_are_send_only_and_bounded_to_three_seconds():
    fake = Fake((204, b""))
    with pytest.raises(SendDisabled):
        fake.client(allow_send=False).chat_action("read", CHAT)
    with pytest.raises(SendDisabled):
        fake.client(allow_send=False).chat_action("typing", CHAT)
    assert fake.calls == []
    bounds = []

    def transport(method, target, body, headers, **bound):
        bounds.append((method, target.split("/")[-1], bound))
        return 204, {}, b""

    client = Linq(config(), transport=transport)
    for action in ("read", "typing", "typing_stop"):
        client.chat_action(action, CHAT)
    deadline = {"deadline": imessage.COSMETIC_SECONDS}
    assert bounds == [
        ("POST", "read", deadline),
        ("POST", "typing", deadline),
        ("DELETE", "typing", deadline),
    ]


def test_shutdown_stops_typing(monkeypatch, caplog):
    monkeypatch.setattr(imessage, "OUTBOX_SECONDS", 0.01)
    caplog.set_level(logging.DEBUG)

    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        stop = asyncio.Event()
        task = asyncio.create_task(adapter.run(stop))
        try:
            while not events():
                await asyncio.sleep(0.01)
            await main.claim_next()
            while TYPING not in linq.actions:
                await asyncio.sleep(0.01)
        finally:
            stop.set()
            await within(task)
        assert linq.actions == [READ, TYPING, TYPING_STOP]
        leaks(caplog.text)

    asyncio.run(within(check()))


def share_transport(chats, share=(204, b"")):
    """A Linq fake for `share-contact-card`: the chat list, then the share answer."""
    calls = []

    def transport(method, target, body, headers, **bound):
        calls.append((method, target, body))
        if method == "GET":
            return 200, {}, json.dumps({"chats": chats, "next_cursor": None}).encode()
        status, payload = share
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, {}, data

    return transport, calls


def test_share_contact_card_posts_once_to_the_direct_chat():
    transport, calls = share_transport([chat(), chat(is_group=True)])
    out = io.StringIO()
    assert imessage.main(["share-contact-card"], ENV, transport, out) == 0
    posts = [call for call in calls if call[0] != "GET"]
    assert posts == [("POST", f"/api/partner/v3/chats/{CHAT}/share_contact_card", None)]
    assert out.getvalue() == "contact card shared\n"
    leaks(out.getvalue())


def test_share_contact_card_fails_without_one_chat_or_a_card():
    transport, calls = share_transport([])
    out = io.StringIO()
    assert imessage.main(["share-contact-card"], ENV, transport, out) == 1
    assert out.getvalue() == "error: expected one direct chat, found 0\n"
    assert {call[0] for call in calls} == {"GET"}
    transport, calls = share_transport([chat()], (404, error(404, 2012)))
    out = io.StringIO()
    assert imessage.main(["share-contact-card"], ENV, transport, out) == 1
    assert out.getvalue().startswith("error: not_found status=404 code=2012\n")
    assert sum(call[0] == "POST" for call in calls) == 1
    leaks(out.getvalue())


def test_get_only_client_cannot_share_the_contact_card():
    fake = Fake((204, b""))
    with pytest.raises(SendDisabled):
        fake.client(allow_send=False).chat_action("share_contact_card", CHAT)
    assert fake.calls == []


# (case, hints as (seconds from sent_at, chat, started), poll after the
# hints, seconds from sent_at at the check, expected hold)
HOLD_CASES = (
    ("no hint at all", (), False, 0.4, 2.6),
    ("hint long ago", ((-300, CHAT, True), (-299, CHAT, False)), True, 0.4, 2.6),
    ("start only, no stop", ((-2, CHAT, True),), False, 0.4, 2.6),
    ("stop only, no start", ((0.5, CHAT, False),), True, 0.5, 2.5),
    (
        "foreign chat hints",
        ((-2, OTHER_CHAT, True), (0.5, OTHER_CHAT, False)),
        True,
        0.5,
        2.5,
    ),
    (
        "typed, stop, no restart",
        ((-2, CHAT, True), (0.5, CHAT, False)),
        True,
        0.5,
        1.5,
    ),
    (
        "typed, stop with poll pending",
        ((-2, CHAT, True), (0.5, CHAT, False)),
        False,
        0.5,
        1.5,
    ),
    (
        "typed, quick: start after sent_at",
        ((0.3, CHAT, True), (0.6, CHAT, False)),
        True,
        0.6,
        1.5,
    ),
    (
        "typed, late stop: never past 3 s",
        ((-2, CHAT, True), (2.5, CHAT, False)),
        True,
        2.5,
        0.5,
    ),
    (
        "typed, then a restart in the gap",
        ((-2, CHAT, True), (0.5, CHAT, False), (1.2, CHAT, True)),
        True,
        1.2,
        18.8,
    ),
)


@pytest.mark.parametrize(
    ("case", "hints", "poll", "at", "hold"), HOLD_CASES, ids=[c[0] for c in HOLD_CASES]
)
def test_dispatch_hold_short_gap_needs_typing_evidence_for_this_text(
    case, hints, poll, at, hold
):
    """NM-297: a text waits QUIET_GAP (1.5 s) after its typing stop only when
    it shows it was typed: a verified start in its chat at most 30 s before its
    sent_at, then a stop after both, no restart. Old, foreign, or missing hints
    keep the 3 s debounce; a restart holds as typing."""

    def row(event_id, sent_at):
        return {
            "event_id": event_id,
            "channel": "imessage",
            "external_thread": CHAT,
            "state": "queued",
            "preview": event_id,
            "sent_at": sent_at.isoformat(timespec="microseconds"),
            "abort_requested": False,
            "tapback": False,
        }

    async def check():
        _main, _service, adapter, _linq, clock = await setup()
        clock.advance(minutes=10)
        t0 = clock()
        adapter._running = True
        adapter._typing_chats = frozenset({CHAT})
        for offset, chat_id, started in hints:
            clock.at = t0 + timedelta(seconds=offset)
            adapter._typing_hint({"chat_id": chat_id}, started)
        if poll:
            await adapter.poll()
        clock.at = t0 + timedelta(seconds=at)
        assert adapter.dispatch_hold([row("e1", t0)]) == pytest.approx(hold), case
        # A new run (configure) forgets the evidence: 3 s again.
        assert adapter.configure() is True
        assert adapter.dispatch_hold([row("e1", t0)]) == pytest.approx(3.0 - at)

    asyncio.run(within(check()))


def test_dispatch_hold_debounces_each_text_and_caps_whole_burst():
    """NM-283 S1: every queued iMessage text head debounces 3 s (before any
    typing webhook) from the latest consecutive same-chat non-tapback text,
    with base+typing clamped to head.sent_at + 20 s, using durable sent_at and
    injected clock."""

    async def check():
        _main, service, adapter, linq, clock = await setup()
        linq.chats.append(chat(id=OTHER_CHAT))
        linq.messages[OTHER_CHAT] = []
        clock.advance(minutes=1)
        t0 = clock()

        def queued_row(
            event_id,
            sent_at,
            *,
            channel="imessage",
            external_thread=CHAT,
            tapback=False,
        ):
            return {
                "event_id": event_id,
                "channel": channel,
                "external_thread": external_thread,
                "state": "queued",
                "preview": event_id,
                "sent_at": sent_at.isoformat(timespec="microseconds"),
                "abort_requested": False,
                "tapback": tapback,
            }

        # Single text at t=0 waits 3 s base debounce (returns duration, not tuple).
        q1 = [queued_row("e1", t0)]
        assert adapter.dispatch_hold(q1) == pytest.approx(3.0)
        clock.advance(seconds=2)
        assert adapter.dispatch_hold(q1) == pytest.approx(1.0)

        # Follow-up at t=3 extends debounce to t=6; follow-up at t=6 extends to t=9.
        clock.advance(seconds=1)
        q2 = [*q1, queued_row("e2", clock())]
        assert adapter.dispatch_hold(q2) == pytest.approx(3.0)
        clock.advance(seconds=3)
        q3 = [*q2, queued_row("e3", clock())]
        assert adapter.dispatch_hold(q3) == pytest.approx(3.0)
        clock.advance(seconds=2.5)
        assert adapter.dispatch_hold(q3) == pytest.approx(0.5)
        clock.advance(seconds=0.5)
        assert adapter.dispatch_hold(q3) == 0

        # Restarted adapter with no in-memory state recomputes the same deadline.
        fresh = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        clock.at = t0 + timedelta(seconds=7)
        assert fresh.dispatch_hold(q3) == pytest.approx(2.0)

        # Whole burst (base + typing) is clamped to head.sent_at + 20 s.
        clock.at = t0 + timedelta(seconds=19.5)
        q_cap = [queued_row("e1", t0), queued_row("e_late", clock())]
        assert adapter.dispatch_hold(q_cap) == pytest.approx(0.5)
        clock.at = t0 + timedelta(seconds=20)
        assert adapter.dispatch_hold(q_cap) == 0
        # An old sent_at admitted after cap expiry never reopens the cap.
        clock.at = t0 + timedelta(seconds=25)
        q_old = [
            queued_row("e1", t0),
            queued_row("e_old", t0 + timedelta(seconds=2)),
        ]
        assert adapter.dispatch_hold(q_old) == 0

        # Boundaries (web, host, other chat, tapback) stop the contiguous run;
        # non-iMessage / tapback heads never wait, while another chat's text
        # head debounces on its own.
        clock.at = t0 + timedelta(seconds=2)
        for boundary, head_wait in (
            (queued_row("w", clock(), channel="web", external_thread="web"), 0.0),
            (queued_row("h", clock(), channel="host", external_thread="host"), 0.0),
            (
                queued_row(
                    "o", clock(), channel="imessage", external_thread=OTHER_CHAT
                ),
                3.0,
            ),
            (queued_row("t", clock(), channel="imessage", tapback=True), 0.0),
        ):
            bounded = [queued_row("e1", t0), boundary, queued_row("after", clock())]
            assert adapter.dispatch_hold(bounded) == pytest.approx(1.0)
            assert adapter.dispatch_hold([boundary]) == pytest.approx(head_wait)
        assert adapter.dispatch_hold([]) == 0
        assert not hasattr(adapter, "_holds")
        assert not hasattr(adapter, "_joins_held")

        # Typing extends up to head.sent_at + 20 s; typing stop removes the
        # typing extension after its woken poll, leaving the quiet gap.
        adapter._running = True
        adapter._typing_chats = frozenset({CHAT})
        clock.at = t0 + timedelta(seconds=1)
        assert adapter._typing_hint({"chat_id": CHAT}, True) is True
        assert adapter.dispatch_hold(q1) == pytest.approx(19.0)
        clock.at = t0 + timedelta(seconds=1.5)
        assert adapter._typing_hint({"chat_id": CHAT}, False) is True
        # Before the woken poll completes, typing extension still holds.
        assert adapter.dispatch_hold(q1) == pytest.approx(18.5)
        await adapter.poll()
        # After the woken poll completes, typing clears; the quiet gap after
        # the stop and the base debounce both end at t=3.
        assert adapter.dispatch_hold(q1) == pytest.approx(1.5)
        clock.at = t0 + timedelta(seconds=3)
        assert adapter.dispatch_hold(q1) == 0

    asyncio.run(within(check()))


def test_will_join_preclaim_burst_acknowledgements():
    """NM-283 S1: t=0, 3, 6 pre-claim burst yields 3 read receipts and 0 queued
    notices."""

    async def check():
        _main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        for n, step in ((1, 0), (2, 3), (3, 3)):
            if step:
                clock.advance(seconds=step)
            linq.inbound(n, f"msg {n}", at=clock())
            await adapter.poll()
            await cosmetics(adapter)
        assert linq.actions == [READ, READ, READ]
        assert linq.texts() == []

    asyncio.run(within(check()))


def test_burst_cap_race_enqueue_first_joins_silently():
    """NM-283 S1: enqueue-first cap race (t=0, t=19.5) with explicit
    transaction gates (no sleep) joins follow-up with 0 queued notices."""
    import threading

    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, "head", at=clock())
        await adapter.poll()
        await cosmetics(adapter)
        head_id = rows("SELECT id FROM main_thread_events ORDER BY seq")[0]["id"]

        clock.advance(seconds=19.5)
        linq.inbound(2, "follow", at=clock())
        enqueue_in_tx = threading.Event()
        release_enqueue = threading.Event()
        claim_ready = threading.Event()
        orig_db = main._db

        async def gated_enqueue_first(operation, *, write=False):
            if write and operation.__name__ == "write_event":

                def wrapped(db):
                    result = operation(db)
                    enqueue_in_tx.set()
                    assert release_enqueue.wait(5)
                    return result

                return await orig_db(wrapped, write=True)
            if write and operation.__name__ == "write":
                claim_ready.set()
            return await orig_db(operation, write=write)

        main._db = gated_enqueue_first
        poll_task = asyncio.create_task(adapter.poll())
        assert await asyncio.to_thread(enqueue_in_tx.wait, 5)
        claim_task = asyncio.create_task(main.claim_next())
        assert await asyncio.to_thread(claim_ready.wait, 5)
        release_enqueue.set()
        await within(poll_task)
        claimed = await within(claim_task)
        main._db = orig_db

        await cosmetics(adapter)
        follow_id = rows("SELECT id FROM main_thread_events ORDER BY seq")[1]["id"]
        assert claimed.id == head_id
        assert [event for event, _ in claimed.joined] == [follow_id]
        assert rows("SELECT event_id, head_id FROM main_thread_joins") == [
            {"event_id": follow_id, "head_id": head_id}
        ]
        assert linq.actions == [READ, READ]
        assert linq.texts() == []

    asyncio.run(within(check()))


def test_burst_cap_race_claim_first_queues_silently():
    """NM-283 S1: claim-first active race (t=0, t=19.5) with explicit SQLite
    write-order gate (no sleep) leaves follow-up queued behind active head with
    one read receipt and no outbound text."""
    import threading

    async def check():
        main, _service, adapter, linq, clock = await setup()
        clock.advance(minutes=1)
        linq.inbound(1, "head", at=clock())
        await adapter.poll()
        await cosmetics(adapter)
        head_id = rows("SELECT id FROM main_thread_events ORDER BY seq")[0]["id"]

        clock.advance(seconds=19.5)
        linq.inbound(2, "behind-active", at=clock())
        enqueue_at_gate = asyncio.Event()
        start_enqueue_tx = asyncio.Event()
        claim_in_tx = threading.Event()
        release_claim = threading.Event()
        enqueue_entering_tx = threading.Event()
        orig_db = main._db

        async def gated_claim_first(operation, *, write=False):
            if write and operation.__name__ == "write":

                def wrapped(db):
                    result = operation(db)
                    claim_in_tx.set()
                    assert release_claim.wait(5)
                    return result

                return await orig_db(wrapped, write=True)
            if write and operation.__name__ == "write_event":
                enqueue_at_gate.set()
                await start_enqueue_tx.wait()
                enqueue_entering_tx.set()
            return await orig_db(operation, write=write)

        main._db = gated_claim_first
        # Let poll() finish adapter-side writes and pause right before enqueue().
        poll_task = asyncio.create_task(adapter.poll())
        await within(enqueue_at_gate.wait())
        claim_task = asyncio.create_task(main.claim_next())
        assert await asyncio.to_thread(claim_in_tx.wait, 5)
        start_enqueue_tx.set()
        assert await asyncio.to_thread(enqueue_entering_tx.wait, 5)
        release_claim.set()
        claimed = await within(claim_task)
        await within(poll_task)
        main._db = orig_db
        await cosmetics(adapter)

        assert claimed.id == head_id and claimed.joined == ()
        assert rows("SELECT event_id, head_id FROM main_thread_joins") == []
        assert [e["state"] for e in events()] == ["dispatching", "queued"]
        assert linq.actions == [READ, READ]
        assert linq.texts() == []

    asyncio.run(within(check()))


def test_nm283_s2_contract_relocation_and_release_media_schema():
    """NM-283 S2: utf16_units / MAX_TEXT_UNITS live in imessage_contract.py
    without changing existing sends, and imessage_release_media schema is
    created additively with phase CHECK and composite PK."""
    import sqlite3

    from nm_svc_agent import imessage, imessage_contract

    assert imessage.utf16_units is imessage_contract.utf16_units
    assert imessage.MAX_TEXT_UNITS == imessage_contract.MAX_TEXT_UNITS == 10_000

    # Existing single-message Linq.send_text boundary behavior is unchanged.
    linq = FakeLinq()
    client = Linq(config(), transport=linq, sleep=lambda _: None)
    assert client.send_text(CHAT, "😀" * 5000, "k-10000")
    with pytest.raises(ValueError, match="text length out of range"):
        client.send_text(CHAT, "😀" * 5000 + "a", "k-10001")

    # imessage_release_media schema is created additively by _initialize.
    with closing(connect("agent")) as db, transaction(db, write=True):
        imessage._initialize(db, "2026-01-01T00:00:00Z")
        cols = [
            r["name"] for r in db.execute("PRAGMA table_info(imessage_release_media)")
        ]
        assert cols == [
            "release_id",
            "message_media_id",
            "attachment_id",
            "phase",
            "failures",
            "terminal_reason",
            "created_at",
            "uploaded_at",
            "dropped_at",
            "updated_at",
        ]
        db.execute(
            """INSERT INTO imessage_release_media
            (release_id,message_media_id,phase,updated_at)
            VALUES ('rel-1','mm-1','pending','2026-01-01T00:00:00Z')"""
        )
        row = dict(
            db.execute(
                "SELECT * FROM imessage_release_media WHERE release_id='rel-1' AND message_media_id='mm-1'"
            ).fetchone()
        )
        assert row["phase"] == "pending"
        assert row["failures"] == 0
        assert row["attachment_id"] is None

        # Composite PK rejects duplicate (release_id, message_media_id).
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO imessage_release_media
                (release_id,message_media_id,phase,updated_at)
                VALUES ('rel-1','mm-1','pending','2026-01-01T00:00:00Z')"""
            )
        # CHECK rejects invalid phases.
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO imessage_release_media
                (release_id,message_media_id,phase,updated_at)
                VALUES ('rel-1','mm-2','sent','2026-01-01T00:00:00Z')"""
            )
        # Re-running _initialize is idempotent and preserves rows.
        imessage._initialize(db, "2026-01-01T00:00:01Z")
        assert (
            db.execute("SELECT COUNT(*) FROM imessage_release_media").fetchone()[0] == 1
        )


class MultipartFakeLinq(FakeLinq):
    """Stateful fake Linq supporting pre-upload create/PUT/DELETE and multipart
    message POSTs with idempotency-key deduplication and injected faults."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.create_calls = []  # (attachment_id, payload)
        self.put_calls = []  # (attachment_id, bytes)
        self.delete_calls = []  # attachment_id
        self.multipart_posts = []  # every POST (key, chat_id, parts, reply_to)
        self.multipart_sent = {}  # key -> (message_id, chat_id, parts, reply_to)
        self.create_errors = []  # queued (status, payload) or Exception for POST /attachments
        self.put_errors = []  # queued (status, payload) or Exception for PUT upload
        self.post_errors = []  # queued (status, payload) or Exception for POST /messages
        self.lose_post_responses = 0
        self._att_seq = 0

    def __call__(self, method, target, body, headers, deadline=None, host=None):
        path = target.split("?")[0]
        if host is not None:
            assert method == "PUT" and "Authorization" not in headers
            att_id = path.rsplit("/", 1)[-1]
            if self.put_errors:
                err = self.put_errors.pop(0)
                if isinstance(err, Exception):
                    raise err
                status, payload = err
                data = (
                    payload
                    if isinstance(payload, bytes)
                    else json.dumps(payload).encode()
                )
                return status, {}, data
            self.put_calls.append((att_id, body))
            return 200, {}, b""
        path = path.removeprefix("/api/partner/v3")
        if method == "POST" and path == "/attachments":
            if self.create_errors:
                err = self.create_errors.pop(0)
                if isinstance(err, Exception):
                    raise err
                status, payload = err
                return status, {}, json.dumps(payload).encode()
            sent = json.loads(body)
            self._att_seq += 1
            att_id = f"a77ac400-1111-4222-8333-{self._att_seq:012d}"
            self.create_calls.append((att_id, sent))
            expires = self.clock() + timedelta(minutes=15)
            return (
                201,
                {},
                json.dumps(
                    {
                        "attachment_id": att_id,
                        "upload_url": f"https://uploads.example.test/up/{att_id}?sig=ok",
                        "http_method": "PUT",
                        "expires_at": expires.isoformat().replace("+00:00", "Z"),
                        "required_headers": {
                            "Content-Type": sent["content_type"],
                            "Content-Length": str(sent["size_bytes"]),
                        },
                    }
                ).encode(),
            )
        if method == "DELETE" and path.startswith("/attachments/"):
            att_id = path.rsplit("/", 1)[-1]
            self.delete_calls.append(att_id)
            return 204, {}, b""
        if method == "POST" and path.endswith("/messages"):
            if self.post_errors:
                err = self.post_errors.pop(0)
                if isinstance(err, Exception):
                    raise err
                status, payload = err
                return status, {}, json.dumps(payload).encode()
            chat_id = path.split("/")[2]
            payload = json.loads(body)["message"]
            key = payload["idempotency_key"]
            parts = payload["parts"]
            reply_to = (payload.get("reply_to") or {}).get("message_id")
            self.multipart_posts.append((key, chat_id, parts, reply_to))
            if key not in self.multipart_sent:
                msg_id = str(uuid5(NAMESPACE_URL, f"mp:{key}"))
                self.multipart_sent[key] = (msg_id, chat_id, parts, reply_to)
            else:
                msg_id = self.multipart_sent[key][0]
            if self.lose_post_responses > 0:
                self.lose_post_responses -= 1
                raise TimeoutError("lost response after Linq accepted")
            return (
                200,
                {},
                json.dumps({"chat_id": chat_id, "message": {"id": msg_id}}).encode(),
            )
        return super().__call__(method, target, body, headers, deadline)


def _legacy_pre_nm283_outbox_next():
    """Exact copy of pre-NM-283 _OUTBOX query for rollback-safety assertions."""
    sql = """SELECT * FROM (
        SELECT o.id,o.event_id,e.external_thread,o.payload,e.format,e.verbosity,
            e.max_chunk_chars,NULL AS media,NULL AS artifact_id,NULL AS name,
            NULL AS mime,NULL AS size,r.reaction,
            CASE WHEN r.id IS NOT NULL THEN e.external_message_id END AS reply_to,
            coalesce(o.created_at,'') AS at,0 AS rank,o.seq,o.acknowledged_at AS acked
        FROM main_thread_outbound o JOIN main_thread_events e ON e.id=o.event_id
        LEFT JOIN main_thread_reactions r ON r.id=o.reaction_id
        WHERE o.channel='imessage'
        UNION ALL
        SELECT id,NULL,NULL,text,:format,:verbosity,0,NULL,NULL,NULL,NULL,NULL,NULL,
            reply_to,created_at,0,seq,acknowledged_at
        FROM main_thread_messages
        UNION ALL
        SELECT a.id,NULL,NULL,'attached '||a.name,:format,:verbosity,0,a.id,
            a.artifact_id,a.name,a.mime,a.size,NULL,m.reply_to,m.created_at,1,a.seq,
            a.acknowledged_at
        FROM main_thread_message_media a JOIN main_thread_messages m ON m.id=a.message_id
    ) WHERE acked IS NULL ORDER BY at,rank,seq LIMIT 1"""
    with closing(connect("agent")) as db, transaction(db):
        return db.execute(
            sql,
            {
                "format": main_thread.MESSAGE_PRESENTATION.format,
                "verbosity": main_thread.MESSAGE_PRESENTATION.verbosity,
            },
        ).fetchone()


def test_nm283_s3_pure_multipart_request_construction_and_linq_send_multipart():
    """NM-283 S3: pure multipart payload builder and Linq.send_multipart enforce
    exact UTF-16, 100-part, UUID, and idempotency-key contracts while leaving
    legacy send_text/send_media untouched."""
    a1 = "11111111-1111-4111-8111-111111111111"
    a2 = "22222222-2222-4222-8222-222222222222"
    rel_key = imessage.release_idempotency_key("rel-abc")
    assert rel_key == imessage.idempotency_key("rel-abc", 0)
    assert "rel-abc" not in rel_key

    body = imessage.build_multipart_message_body(
        "first\n\nsecond", (a1, a2), rel_key, reply_to=MESSAGE
    )
    assert body == {
        "message": {
            "parts": [
                {"type": "text", "value": "first\n\nsecond"},
                {"type": "media", "attachment_id": a1},
                {"type": "media", "attachment_id": a2},
            ],
            "idempotency_key": rel_key,
            "reply_to": {"message_id": MESSAGE},
        }
    }
    # No reply_to key when omitted.
    assert (
        "reply_to"
        not in imessage.build_multipart_message_body("ok", (), rel_key)["message"]
    )

    # Exact boundaries: 10_000 UTF-16 units OK, 10_001 rejected; 99 media OK, 100 rejected.
    assert imessage.build_multipart_message_body("😀" * 5000, (), rel_key)
    with pytest.raises(ValueError, match="text length out of range"):
        imessage.build_multipart_message_body("😀" * 5000 + "a", (), rel_key)
    with pytest.raises(ValueError, match="text length out of range"):
        imessage.build_multipart_message_body("", (), rel_key)

    uuids_99 = tuple(f"11111111-1111-4111-8111-{i:012d}" for i in range(99))
    built_99 = imessage.build_multipart_message_body("ok", uuids_99, rel_key)
    assert len(built_99["message"]["parts"]) == 100
    with pytest.raises(ValueError, match="too many message parts"):
        imessage.build_multipart_message_body("ok", (*uuids_99, a1), rel_key)
    with pytest.raises(ValueError, match="attachment ids must be UUIDs"):
        imessage.build_multipart_message_body("ok", ("not-a-uuid",), rel_key)
    with pytest.raises(ValueError, match="reply_to must be a UUID"):
        imessage.build_multipart_message_body("ok", (), rel_key, reply_to="bad")

    # Linq.send_multipart enforces GET-only SendDisabled and sends exact body.
    clock = Clock()
    linq = MultipartFakeLinq(clock)
    ro_client = Linq(config(), transport=linq, sleep=lambda _: None, allow_send=False)
    with pytest.raises(SendDisabled):
        ro_client.send_multipart(CHAT, "hi", (a1,), rel_key)
    rw_client = Linq(config(), transport=linq, sleep=lambda _: None)
    msg_id = rw_client.send_multipart(
        CHAT, "hi\n\nbye", (a1, a2), rel_key, reply_to=MESSAGE
    )
    assert msg_id == linq.multipart_sent[rel_key][0]
    assert linq.multipart_posts == [
        (
            rel_key,
            CHAT,
            [
                {"type": "text", "value": "hi\n\nbye"},
                {"type": "media", "attachment_id": a1},
                {"type": "media", "attachment_id": a2},
            ],
            MESSAGE,
        )
    ]


def test_nm283_s3_send_reply_restart_after_one_upload_and_created_reset(monkeypatch):
    """NM-283 S3: restart after media 1 is uploaded and media 2 is only created
    skips media 1 (no re-create/re-upload), trashes media 2's orphaned created
    attachment and resets it to pending, then sends one ordered multipart POST
    and atomically acknowledges release + all held source rows."""
    from nm_svc_agent import media as media_mod

    store = {"art-1": b"bytes-one", "art-2": b"bytes-two"}
    monkeypatch.setattr(media_mod, "content", lambda aid: store.get(aid))

    async def check():
        clock = Clock()
        linq = MultipartFakeLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        clock.advance(minutes=1)
        head_ext = linq.inbound(1, "hello", at=clock())
        await adapter.poll()
        head_id = rows("SELECT id FROM main_thread_events ORDER BY seq")[0]["id"]
        await main.claim_next()
        await main.transition(head_id, "running")

        m1 = await main.add_message(
            "part one",
            head_id,
            [
                {
                    "artifact_id": "art-1",
                    "name": "one.png",
                    "mime": "image/png",
                    "size": 9,
                }
            ],
        )
        m2 = await main.add_message(
            "part two",
            None,
            [
                {
                    "artifact_id": "art-2",
                    "name": "two.pdf",
                    "mime": "application/pdf",
                    "size": 9,
                }
            ],
        )
        rel = await main.create_reply_release(head_id)
        out = await main.next_outbound("imessage")
        assert out is not None and out.release_id == rel.id
        assert len(out.release_media) == 2

        # Media 1 PUT succeeds; media 2 PUT fails transiently after create committed.
        linq.put_errors = [(200, b""), (503, b"")]
        assert await adapter.send_reply(out) == "wait"
        assert len(linq.create_calls) == 2
        att1_id, att2_orphan_id = linq.create_calls[0][0], linq.create_calls[1][0]
        assert len(linq.multipart_posts) == 0
        assert rows("SELECT acknowledged_at FROM main_thread_reply_releases") == [
            {"acknowledged_at": None}
        ]
        phases = {
            r["message_media_id"]: (r["phase"], r["attachment_id"], r["failures"])
            for r in rows("SELECT * FROM imessage_release_media")
        }
        assert phases[out.release_media[0].id] == ("uploaded", att1_id, 0)
        assert phases[out.release_media[1].id] == ("created", att2_orphan_id, 1)
        assert rows("SELECT * FROM imessage_attachment_trash") == []

        # Simulated process restart: fresh adapter (empty _release_uploads cache).
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        clock.advance(minutes=1)
        await restarted.poll()
        assert await restarted.send_reply(out) == "sent"

        # Media 1 was NEVER recreated or re-uploaded; media 2 was reset & replaced.
        assert len(linq.create_calls) == 3
        att2_new_id = linq.create_calls[2][0]
        assert linq.put_calls == [(att2_new_id, b"bytes-two")]
        # Exact single multipart POST with text + [att1, att2_new] in source order.
        expected_key = imessage.release_idempotency_key(rel.id)
        assert linq.multipart_posts == [
            (
                expected_key,
                CHAT,
                [
                    {"type": "text", "value": "part one\n\npart two"},
                    {"type": "media", "attachment_id": att1_id},
                    {"type": "media", "attachment_id": att2_new_id},
                ],
                head_ext,
            )
        ]
        # Atomic terminal ack: release + all held source messages & media share ack time.
        rel_row = rows(
            "SELECT * FROM main_thread_reply_releases WHERE id=?", (rel.id,)
        )[0]
        assert rel_row["outcome"] == "sent" and rel_row["acknowledged_at"]
        for r in rows(
            "SELECT acknowledged_at FROM main_thread_messages WHERE id IN (?,?)",
            (m1, m2),
        ):
            assert r["acknowledged_at"] == rel_row["acknowledged_at"]
        for r in rows(
            "SELECT acknowledged_at FROM main_thread_message_media WHERE message_id IN (?,?)",
            (m1, m2),
        ):
            assert r["acknowledged_at"] == rel_row["acknowledged_at"]
        # Adapter progress rows cleaned up; orphan + uploaded attachments scheduled for trash.
        assert rows("SELECT * FROM imessage_release_media") == []
        trashed = {
            r["attachment_id"]
            for r in rows("SELECT attachment_id FROM imessage_attachment_trash")
        }
        assert trashed == {att2_orphan_id, att1_id, att2_new_id}
        # Both new release-aware outbox and copied pre-NM-283 legacy outbox are empty.
        assert await main.next_outbound("imessage") is None
        assert await main.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None

    asyncio.run(within(check()))


def test_nm283_s3_send_reply_lost_final_post_response_idempotency(monkeypatch):
    """NM-283 S3: a timeout / lost final POST response retains uploaded media
    rows, skips re-upload on restart, retries byte-identical body with the same
    stable release idempotency key, and produces exactly one Linq message."""
    from nm_svc_agent import media as media_mod

    store = {"art-1": b"payload-1"}
    monkeypatch.setattr(media_mod, "content", lambda aid: store.get(aid))

    async def check():
        clock = Clock()
        linq = MultipartFakeLinq(clock)
        main, service, adapter, _, _ = await setup(linq, clock)
        clock.advance(minutes=1)
        head_ext = linq.inbound(1, "q", at=clock())
        await adapter.poll()
        head_id = rows("SELECT id FROM main_thread_events ORDER BY seq")[0]["id"]
        await main.claim_next()
        await main.transition(head_id, "running")
        await main.add_message(
            "bundle answer",
            head_id,
            [{"artifact_id": "art-1", "name": "f.png", "mime": "image/png", "size": 9}],
        )
        await main.create_reply_release(head_id)
        out = await main.next_outbound("imessage")

        # Lose final POST responses (exhausting Linq._request retries) AFTER fake
        # Linq accepted the message on the very first POST.
        linq.lose_post_responses = imessage.RETRIES + 1
        assert await adapter.send_reply(out) == "wait"
        assert len(linq.create_calls) == 1 and len(linq.put_calls) == 1
        assert len(linq.multipart_posts) == imessage.RETRIES + 1
        assert len(linq.multipart_sent) == 1
        # Not acknowledged yet; uploaded attachment NOT trashed; progress retained.
        assert rows("SELECT acknowledged_at FROM main_thread_reply_releases") == [
            {"acknowledged_at": None}
        ]
        assert rows("SELECT phase FROM imessage_release_media") == [
            {"phase": "uploaded"}
        ]
        assert rows("SELECT * FROM imessage_attachment_trash") == []

        # Restart and retry after backoff: zero new uploads, identical POST body/key.
        restarted = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        clock.advance(minutes=1)
        await restarted.poll()
        assert await restarted.send_reply(out) == "sent"
        assert len(linq.create_calls) == 1 and len(linq.put_calls) == 1
        assert len(linq.multipart_posts) == imessage.RETRIES + 2
        assert all(p == linq.multipart_posts[0] for p in linq.multipart_posts)
        assert linq.multipart_posts[0][3] == head_ext
        # Exactly one unique Linq message created across all retries + restart.
        assert len(linq.multipart_sent) == 1
        assert rows("SELECT * FROM imessage_release_media") == []
        assert await main.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None

    asyncio.run(within(check()))


def test_nm283_s3_send_reply_permanent_sibling_failure_all_dropped_and_whole_drop(
    monkeypatch, caplog
):
    """NM-283 S3: (A) one permanently failed medium (artifact_gone or
    UNDELIVERABLE or MEDIA_ATTEMPTS exhausted) drops only itself, trashes any
    created attachment, emits one host _note (no iMessage), and sends text plus
    uploaded siblings in source order; (B) all media dropped still sends the
    coalesced text; (C) permanent whole-release refusal atomically acks release
    and all held source rows so both new and legacy outboxes are empty;
    (D) legacy unheld message+media via adapter.drain() remains unchanged."""
    from nm_svc_agent import media as media_mod

    caplog.set_level(logging.WARNING)
    store = {
        "art-1": b"one",
        "art-3": b"three",
        "art-leg": b"legacy",
        "art-drop": b"drop",
    }
    monkeypatch.setattr(media_mod, "content", lambda aid: store.get(aid))

    async def check():
        clock = Clock()
        linq = MultipartFakeLinq(clock)
        main, _service, adapter, _, _ = await setup(linq, clock)

        # Subcase A: 3 media; m1 uploads, m2 fails permanently (missing artifact), m3 uploads.
        clock.advance(minutes=1)
        linq.inbound(1, "sub-a", at=clock())
        await adapter.poll()
        h1 = rows("SELECT id FROM main_thread_events ORDER BY seq")[-1]["id"]
        await main.claim_next()
        await main.transition(h1, "running")
        await main.add_message(
            "alpha",
            None,
            [
                {
                    "artifact_id": "art-1",
                    "name": "1.png",
                    "mime": "image/png",
                    "size": 3,
                },
                {
                    "artifact_id": "art-missing",
                    "name": "2.png",
                    "mime": "image/png",
                    "size": 3,
                },
            ],
        )
        await main.add_message(
            "beta",
            None,
            [{"artifact_id": "art-3", "name": "3.png", "mime": "image/png", "size": 5}],
        )
        rel1 = await main.create_reply_release(h1)
        out1 = await main.next_outbound("imessage")
        assert await adapter.send_reply(out1) == "sent"
        att1 = linq.create_calls[0][0]
        att3 = linq.create_calls[1][0]
        key1 = imessage.release_idempotency_key(rel1.id)
        assert linq.multipart_posts[-1] == (
            key1,
            CHAT,
            [
                {"type": "text", "value": "alpha\n\nbeta"},
                {"type": "media", "attachment_id": att1},
                {"type": "media", "attachment_id": att3},
            ],
            None,
        )
        # Exactly one host notice; zero extra iMessage failure texts.
        assert notices() == ["imessage delivery failed: alpha beta"]
        assert len(linq.multipart_sent) == 1
        assert await main.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None
        await main.transition(h1, "completed", "completed")

        # Subcase B: all media fail (one UNDELIVERABLE 400 on PUT, one exhausted 8 attempts)
        # -> coalesced text is still sent as a 1-part bundle, host notice once.
        clock.advance(minutes=1)
        linq.inbound(2, "sub-b", at=clock())
        await adapter.poll()
        h2 = rows("SELECT id FROM main_thread_events ORDER BY seq")[-1]["id"]
        await main.claim_next()
        await main.transition(h2, "running")
        await main.add_message(
            "text survives",
            None,
            [
                {
                    "artifact_id": "art-1",
                    "name": "u.png",
                    "mime": "image/png",
                    "size": 3,
                },
                {
                    "artifact_id": "art-3",
                    "name": "e.png",
                    "mime": "image/png",
                    "size": 5,
                },
            ],
        )
        rel2 = await main.create_reply_release(h2)
        out2 = await main.next_outbound("imessage")
        # Medium 1 PUT gets permanent 400 UNDELIVERABLE; medium 2 fails create 8 times.
        linq.put_errors = [(400, error(400, 1004))]
        linq.create_errors = [(500, error(500, 3006))] * imessage.MEDIA_ATTEMPTS
        # First 7 retryable attempts return "wait"; 8th drops medium 2 and sends text-only.
        for _ in range(imessage.MEDIA_ATTEMPTS - 1):
            assert await adapter.send_reply(out2) == "wait"
            clock.advance(minutes=10)
        assert await adapter.send_reply(out2) == "sent"
        # Medium 1's created attachment (which failed PUT with 400) was trashed.
        m1_created_att = linq.create_calls[2][0]
        trashed = {
            r["attachment_id"]
            for r in rows("SELECT attachment_id FROM imessage_attachment_trash")
        }
        assert m1_created_att in trashed
        key2 = imessage.release_idempotency_key(rel2.id)
        assert linq.multipart_posts[-1] == (
            key2,
            CHAT,
            [{"type": "text", "value": "text survives"}],
            None,
        )
        # Exactly one host notice for rel2 despite two dropped media.
        assert notices() == [
            "imessage delivery failed: alpha beta",
            "imessage delivery failed: text survives",
        ]
        assert await main.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None
        await main.transition(h2, "completed", "completed")

        # Subcase C: permanent whole-release refusal on final POST -> dropped +
        # atomic ack of release and all source rows; both outboxes empty.
        clock.advance(minutes=1)
        linq.inbound(3, "sub-c", at=clock())
        await adapter.poll()
        h3 = rows("SELECT id FROM main_thread_events ORDER BY seq")[-1]["id"]
        await main.claim_next()
        await main.transition(h3, "running")
        m_drop = await main.add_message(
            "whole drop",
            None,
            [
                {
                    "artifact_id": "art-drop",
                    "name": "d.png",
                    "mime": "image/png",
                    "size": 4,
                }
            ],
        )
        rel3 = await main.create_reply_release(h3)
        out3 = await main.next_outbound("imessage")
        linq.post_errors = [(403, error(403, 2024))]
        assert await adapter.send_reply(out3) == "dropped"
        rel3_row = rows(
            "SELECT * FROM main_thread_reply_releases WHERE id=?", (rel3.id,)
        )[0]
        assert rel3_row["outcome"] == "dropped" and rel3_row["acknowledged_at"]
        assert rows(
            "SELECT acknowledged_at FROM main_thread_messages WHERE id=?", (m_drop,)
        ) == [{"acknowledged_at": rel3_row["acknowledged_at"]}]
        assert rows(
            "SELECT acknowledged_at FROM main_thread_message_media WHERE message_id=?",
            (m_drop,),
        ) == [{"acknowledged_at": rel3_row["acknowledged_at"]}]
        assert rows("SELECT * FROM imessage_release_media") == []
        assert await main.next_outbound("imessage") is None
        assert await main.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None
        await main.transition(h3, "completed", "completed")

        # Subcase D: legacy unheld add_message + media via existing drain() is unchanged
        # (sends 2 separate one-part POSTs: text first, then media).
        clock.advance(minutes=1)
        await main.add_message(
            "legacy single",
            None,
            [
                {
                    "artifact_id": "art-leg",
                    "name": "leg.png",
                    "mime": "image/png",
                    "size": 6,
                }
            ],
        )
        posts_before = len(linq.multipart_posts)
        await adapter.drain()
        clock.advance(seconds=4)
        await adapter.drain()
        assert await main.next_outbound("imessage") is None
        legacy_posts = linq.multipart_posts[posts_before:]
        assert len(legacy_posts) == 2
        assert legacy_posts[0][2] == [{"type": "text", "value": "legacy single"}]
        assert len(legacy_posts[1][2]) == 1 and legacy_posts[1][2][0]["type"] == "media"

    asyncio.run(within(check()))
    leaks(caplog.text)
