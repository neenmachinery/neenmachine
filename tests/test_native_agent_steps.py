"""Tool steps: redaction of every stored and streamed string, and the detail API."""

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import closing
from dataclasses import replace

import pytest
from nm_core.db import connect, transaction
from nm_svc_agent import redaction
from nm_svc_agent.conversations import message
from nm_svc_agent.main_thread import (
    MainThread,
    ReplayTurn,
    _project_message,
    _project_steps,
    step_id,
)
from nm_svc_agent.redaction import MARGIN, bounded, redact
from nm_svc_agent.steps import (
    LINE,
    Call,
    LiveReasoning,
    Reasoning,
    args_line,
    detail,
    reasoning_id,
    timing,
)
from test_native_agent_main_api import mounted, within
from test_native_agent_main_thread import legacy_conversation, rows

# Obviously fake private values, in the shapes the manifest secrets take.
ENV = {
    "LINQ_API_KEY": "linq-fake-key-0123456789",
    "LINQ_FROM_NUMBER": "+1 (555) 555-0101",
    "NM_AGENT_IMESSAGE_ALLOWED_SENDERS": "555-555-0102, Sender@Example.test",
}


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("-----BEGIN RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----", ""),
        ("key sk-" + "a" * 20, "key "),
        ("ghp_" + "a" * 24, ""),
        ("github_pat_" + "a" * 24, ""),
        ("xoxb-" + "a" * 12, ""),
        ("AKIA" + "A" * 16, ""),
        ("AIza" + "a" * 32, ""),
        ("glpat-" + "a" * 20, ""),
        ("Authorization: Bearer abcdefghij", "Authorization: "),
        ("curl -H 'bearer abcdefghij'", "curl -H 'bearer "),
        ("https://user:pass@host/x", "https://"),
        ("/x?token=abc&b=1", "/x?token="),
        ("run --password hunter22", "run --password "),
        ('DB_PASSWORD="hunter22"', "DB_PASSWORD="),
        # Exact private values: raw, normalized, any case.
        ("key linq-fake-key-0123456789", "key "),
        ("from +1 (555) 555-0101", "from "),
        ("line +15555550101", "line "),
        ("sender 555-555-0102", "sender "),
        ("sender +15555550102", "sender "),
        ("mail SENDER@example.test", "mail "),
        # URL-encoded, digits-only, and national forms (as Linq queries send them).
        ("/chats?from=%2B15555550101", "/chats?from="),
        ("id_15555550102", "id_"),
        ("national 5555550101", "national "),
        ("mail sender%40example.test", "mail "),
    ],
)
def test_redact_removes_each_secret_and_private_value(text, kept):
    out = redact(text, ENV)
    assert out.startswith(kept) and "[redacted]" in out, out
    assert not any(v in out for v in ("aaaa", "AAAA", "hunter22", "abcdefghij"))


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        (f"call {number} now", "call [phone] now")
        for number in (
            "+15555550100",
            "+442079460123",
            "(212) 555-0123",
            "212-555-0123",
        )
    ]
    + [
        # Right after a JSON escape, as in encoded arguments and JSON results.
        ('"list:\\n+14165550199\\n(416) 555-0198"', '"list:\\n[phone]\\n[phone]"'),
        ("x\\t416-555-0197\\r+14165550196", "x\\t[phone]\\r[phone]"),
        ('"a\\u000b+14165550195"', '"a\\u000b[phone]"'),
    ],
)
def test_redact_phone_numbers(text, redacted):
    assert redact(text, {}) == redacted


def test_redact_reads_the_service_env_once_without_exporting_it(tmp_path, monkeypatch):
    """LINQ_API_KEY lives only in `.env`; the process environment still wins."""
    (tmp_path / ".env").write_text(
        "LINQ_API_KEY=fake-dotenv-token\nLINQ_FROM_NUMBER=+15555550103\n"
    )
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    monkeypatch.delenv("LINQ_API_KEY", raising=False)
    monkeypatch.setenv("LINQ_FROM_NUMBER", "+15555550104")
    monkeypatch.setattr(redaction, "_private", ())
    redaction.load()
    # Read once: a later `.env` edit, even an invalid one, changes nothing.
    (tmp_path / ".env").write_text("not an assignment\n")
    out = redact("key fake-dotenv-token id_15555550104 id_15555550103")
    assert out == "key [redacted] id_[redacted] id_15555550103"
    assert "LINQ_API_KEY" not in os.environ


def test_redact_keeps_ordinary_text():
    text = "ts 1734567890 sha 3f2a5550123456 short=abc other@example.test"
    assert redact(text, {"LINQ_API_KEY": "abc", "LINQ_FROM_NUMBER": ""}) == text


def test_secrets_crossing_the_cut_and_the_window_edge_stay_redacted():
    token = "ghp_" + "b" * 30
    crossing = args_line({"command": "x" * (LINE - 5) + " " + token})
    assert crossing.endswith("…") and "ghp_" not in crossing and "bbb" not in crossing
    # A long key shrinks to one marker; the text after it moves into the
    # kept part, so a token split at the first window's edge must not leak.
    key = (
        "-----BEGIN RSA PRIVATE KEY-----" + "A" * 2100 + "-----END RSA PRIVATE KEY-----"
    )
    filler = "y" * (LINE + MARGIN - 9 - len(key)) + " "
    kept, cut = bounded(key + filler + token + " tail", LINE)
    assert "ghp_" not in kept and "bbb" not in kept, kept
    assert kept.endswith(" [redacted] tail") and not cut


def call(arguments, result=None):
    return Call(0, "c1", "bash", arguments, False, "done", result)


def turn(*steps):
    return ReplayTurn("t1", "completed", None, (), steps=steps)


STARTED = "2026-12-18T10:00:00.000000+00:00"


@pytest.mark.parametrize(
    ("result", "started", "expected"),
    [
        (
            {"started_at": STARTED, "ended_at": "2026-12-18T10:00:02.5+00:00"},
            None,
            (STARTED, 2500),
        ),
        (
            {"started_at": STARTED, "ended_at": "2026-12-18T09:59:59+00:00"},
            None,
            (STARTED, 0),
        ),
        (
            {"started_at": STARTED, "ended_at": "2026-12-18T10:00:01"},
            None,
            (None, None),
        ),
        ({"started_at": STARTED, "ended_at": "soon"}, STARTED, (STARTED, None)),
        ({"started_at": STARTED}, None, (None, None)),
        (None, STARTED, (STARTED, None)),
        (None, 12, (None, None)),
    ],
)
def test_timing_is_zeta_tool_timing_or_null(result, started, expected):
    """Only zeta's tool_timing_v1 fields give timing; anything else is null."""
    found = timing(replace(call({}, result), started_at=started))
    assert (found["started_at"], found["duration_ms"]) == expected


def test_replay_ignores_a_redactor_change(monkeypatch):
    """First write wins: a later replay with another redaction never raises."""
    monkeypatch.setattr(redaction, "_private", ())

    async def check():
        main = await MainThread.open()
        conversation = main.conversation_id
        step = call({"command": "echo private-value-1"})
        for value in ("", "private-value-1"):
            monkeypatch.setenv("LINQ_API_KEY", value)
            redaction.load()
            with closing(connect("agent")) as db, transaction(db, write=True):
                _project_steps(db, conversation, "root", turn(step))
        stored = rows(
            "SELECT m.tool,d.detail FROM messages m JOIN message_detail d ON d.message_id=m.id"
        )
        assert len(stored) == 1
        assert json.loads(stored[0]["tool"])["args"] == "echo private-value-1"
        with closing(connect("agent")) as db, transaction(db, write=True):
            user = message(json.loads(stored[0]["tool"])["call_id"], "user", "x")
            with pytest.raises(ValueError, match="conflicting transcript replay"):
                _project_message(db, conversation, user)

    asyncio.run(check())


def test_detail_never_keeps_spill_paths_and_stays_bounded():
    note = (
        "head\n\n[output truncated: 9 bytes total; full output saved to "
        "/home/u/spill/a b.txt. Read it with read using offset/limit.]\n\n"
    )
    value = json.loads(
        detail(
            call(
                {"command": "\x01" * 16000, "cwd": "/w"},
                {"content": note, "is_error": False, "content_blocks": []},
            )
        )
    )
    assert (
        "spill" not in json.dumps(value) and "[path omitted]" in value["result"]["text"]
    )
    assert len(json.dumps(value, ensure_ascii=False).encode()) <= 48 * 1024
    assert value["args"]["truncated"]


def test_step_detail_is_main_thread_steps_only():
    async def check():
        main, _, client, _ = await mounted()
        conversation = main.conversation_id
        step = call(
            {"command": "ls"},
            {
                "content": "ok",
                "is_error": False,
                "structured_content": {"exit_code": 0, "stdout": "a\n", "stderr": ""},
            },
        )
        with closing(connect("agent")) as db, transaction(db, write=True):
            _project_steps(db, conversation, "root", turn(step))
            _project_message(db, conversation, message("user-1", "user", "hi"))
        tool = rows("SELECT id FROM messages WHERE role='tool'")[0]["id"]
        legacy_conversation("Old", value=message("legacy-tool", "tool", ""))
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute("INSERT INTO message_detail VALUES ('legacy-tool','{}')")
        async with client:
            found = await within(client.get(f"/agent/api/main/steps/{tool}"))
            assert found.status_code == 200
            assert found.json()["args"] == {"text": "ls", "truncated": False}
            assert found.json()["result"]["stdout"] == "a\n"
            for missing in ("user-1", "legacy-tool", "nope"):
                response = await within(client.get(f"/agent/api/main/steps/{missing}"))
                assert response.status_code == 404, missing
                assert response.json()["code"] == "not_found"

    asyncio.run(check())


def test_live_step_replays_after_last_event_id_and_details_from_memory():
    """A running call answers the steps endpoint from its live frames, and a
    resumed SSE stream replays the new fields."""

    async def check():
        _, service, client, _ = await mounted()
        cursor = (await service.snapshot())["last_event_id"]
        call = {"id": "c1", "name": "bash", "arguments": {"command": "ls /w"}}
        result = {
            "tool_call_id": "c1",
            "content": "ok",
            "is_error": False,
            "structured_content": {"exit_code": 0, "stdout": "a\n", "stderr": ""},
            "started_at": STARTED,
            "ended_at": "2026-12-18T10:00:00.400000+00:00",
        }
        start = {"event": "tool_start", "tool_call": call, "started_at": STARTED}
        await service.runner._publish_live("root", "s-1", start)
        id = step_id("root", "c1")
        async with client:
            running = await within(client.get(f"/agent/api/main/steps/{id}"))
            assert running.status_code == 200
            assert running.json() == {"args": {"text": "ls /w", "truncated": False}}
            end = start | {"event": "tool_end", "tool_result": result}
            await service.runner._publish_live("root", "s-1", end)
            ended = await within(client.get(f"/agent/api/main/steps/{id}"))
            assert ended.json()["result"]["stdout"] == "a\n"
        resumed = service.events(cursor + 1)  # as after Last-Event-ID: cursor + 1
        frame = await within(anext(resumed))
        assert frame.split("\n")[:2] == [f"id: {cursor + 2}", "event: tool"]
        tool = json.loads(frame.split("\n")[2].removeprefix("data: "))
        assert tool["call_id"] == id and tool["status"] == "done"
        assert (tool["args"], tool["result"], tool["exit_code"]) == ("ls /w", "a", 0)
        assert (tool["started_at"], tool["duration_ms"]) == (STARTED, 400)

    asyncio.run(check())


def test_step_detail_survives_a_commit_during_the_database_read():
    """A turn's commit clears the live map: a read that races it still answers."""

    async def check():
        _, service, client, _ = await mounted()
        call = {"id": "c1", "name": "bash", "arguments": {"command": "ls /w"}}
        start = {"event": "tool_start", "tool_call": call}
        await service.runner._publish_live("root", "s-1", start)
        id = step_id("root", "c1")
        read = service.thread._db

        async def commit_after_read(query):
            # The row is not written yet when the query runs; the commit lands
            # right after and clears the live map.
            found = await read(query)
            service.runner.steps.committed([id])
            return found

        service.thread._db = commit_after_read
        async with client:
            response = await within(client.get(f"/agent/api/main/steps/{id}"))
            assert response.status_code == 200, "a racing commit is not a 404"
            assert response.json() == {"args": {"text": "ls /w", "truncated": False}}

    asyncio.run(check())


def thinking(delta):
    return {"event": "assistant_delta", "kind": "thinking", "delta": delta}


def observe(live, *frames):
    return [view for frame in frames for view in live.observe("root", frame)]


START = {"event": "turn_start", "data": {"turn": 1, "turn_id": "t1"}}


def test_live_reasoning_rejoin_reset_and_recount():
    """A rejoin resends the streaming message's runs merged: only new text is
    sent. A reset attempt replaces its block. Each committed message recounts,
    so a blank run or an unknown turn never shifts a later id."""
    live = LiveReasoning()
    first = reasoning_id("root", "t1", 0)
    assert observe(live, thinking("before any turn ")) == [], "no turn id: no view"
    sent = observe(live, START, thinking("one two "), thinking("three"))
    assert [(v["id"], v["text"], v["replace"]) for v in sent] == [
        (first, "one two", True)
    ], "the last word waits; a block's first view replaces"
    # A join while the run streams: zeta resends the run merged.
    live.join("t1", 0)
    again = observe(live, thinking("one two three four "))
    assert [(v["id"], v["text"], v["replace"]) for v in again] == [
        (first, " three four", False)
    ], "no repeated text after a rejoin"
    # The attempt fails: the retry's run takes the same id and replaces it.
    retry = observe(live, {"event": "assistant_reset"}, thinking("fresh start "))
    assert [(v["id"], v["text"], v["replace"]) for v in retry][-1] == (
        first,
        "fresh start",
        True,
    )
    # Blank thinking is no part and takes no ordinal; the message recounts.
    blank = observe(
        live,
        {"event": "tool_start"},
        thinking("  \n "),
        {
            "event": "assistant_message",
            "message": {
                "content": [
                    {"type": "thinking", "text": "fresh start", "signature": "s"},
                    {"type": "thinking", "text": " "},
                ]
            },
        },
        thinking("next block"),
        {"event": "agent_end"},
    )
    assert {v["id"] for v in blank} == {reasoning_id("root", "t1", 1)}
    assert "".join(v["text"] for v in blank) == "next block"
    # A join counts the open tail's committed parts.
    live.join("t1", 5)
    joined = observe(live, thinking("later "))
    assert [v["id"] for v in joined] == [reasoning_id("root", "t1", 5)]
    # A new turn starts at ordinal 0 again.
    other = observe(live, {**START, "data": {"turn_id": "t2"}}, thinking("t2 "))
    assert [v["id"] for v in other] == [reasoning_id("root", "t2", 0)]


TOKEN = "ghp_" + "Zq9" * 12


def digits(secret):
    """Each group of a phone number's digits, as the redactor must hide it."""
    return re.findall(r"[0-9]{2,}", secret)


def words(secret):
    """Every 4-character piece of a secret value."""
    return {secret[i : i + 4] for i in range(len(secret) - 3)}


@pytest.mark.parametrize(
    ("secret", "fragments"),
    [
        ("+14165550123", digits("+14165550123")),
        ("+1 416 555 0123", ["+1", "416", "555", "0123"]),
        ("416-555-0123", ["416", "555", "0123"]),
        ("416.555.0123", ["416", "555", "0123"]),
        ("(416) 555-0123", ["416", "555", "0123"]),
        ("+1 (416) 555-0123", ["+1", "416", "555", "0123"]),
        # A run of phone characters longer than the look-back.
        ("416 555 0123" + " 7" * 50, ["416", "555", "0123"]),
        # The configured line and sender, in the forms their values take.
        ("+1 (555) 555-0101", ["+1", "555", "0101"]),
        ("+15555550101", digits("+15555550101")),
        ("555-555-0102", ["555", "0102"]),
        ("%2B15555550101", [*digits("%2B15555550101"), "%2B1"]),
        ("Sender%40Example.test", words("Sender%40Example.test")),
        ("linq-fake-key-0123456789", words("linq-fake-key-0123456789")),
        (TOKEN, words(TOKEN)),
        ('--password "multi secret phrase"', words("multi secret phrase")),
    ],
)
def test_live_reasoning_never_sends_part_of_a_secret(monkeypatch, secret, fragments):
    """However the deltas split a secret, no frame, and no text the web builds
    from the frames (append, or replace), ever holds a piece of it."""
    monkeypatch.setattr(redaction, "_private", redaction._private_values(ENV))
    text = f"call {secret} now, then stop."
    splits = [list(text)] + [[text[:k], text[k:]] for k in range(1, len(text))]
    for deltas in splits:
        live = LiveReasoning()
        built = ""
        frames = [START, *map(thinking, deltas), {"event": "agent_end"}]
        for view in observe(live, *frames):
            built = view["text"] if view["replace"] else built + view["text"]
            leaked = [f for f in fragments if f in view["text"] or f in built]
            assert not leaked, (deltas, view, built)
        assert built == redact(text), "the whole text arrives, redacted"


def test_live_reasoning_stays_linear_on_a_long_word():
    """A long unbroken run, then more deltas: each delta costs one pass. A
    quadratic scan takes minutes here; the child process is killed at 10 s.
    The text stays under the kept size, so every delta is scanned."""
    code = """if True:
        from nm_svc_agent.steps import LiveReasoning
        live = LiveReasoning()
        live.observe("root", {"event": "turn_start", "data": {"turn_id": "t1"}})
        for delta in ["x" * 9000, *[" word"] * 200]:
            live.observe(
                "root",
                {"event": "assistant_delta", "kind": "thinking", "delta": delta},
            )
    """
    subprocess.run([sys.executable, "-c", code], check=True, timeout=10)


def test_live_reasoning_replaces_when_a_secret_completes_late():
    """A redaction that changes text already sent replaces the block."""
    live = LiveReasoning()
    observe(live, START)
    one = observe(live, thinking("-----BEGIN RSA PRIVATE KEY----- AAAA "))
    assert one and "AAAA" not in repr(one)
    views = observe(live, thinking("BBBB -----END RSA PRIVATE KEY----- ok "))
    assert views and "BBBB" not in repr(views)


def test_reasoning_rows_are_shaped_for_the_api_and_stay_out_of_search(monkeypatch):
    """A reasoning row: preview text, `reasoning` fields, no `tool`; the full
    redacted text through the steps endpoint; never in the search index."""
    monkeypatch.setenv("NM_AGENT_PROVIDER", "codex")
    text = "zebra " * 100 + "token=abc123"

    async def check():
        main, service, client, _ = await mounted()
        conversation = main.conversation_id
        step = Reasoning(0, 0, text)
        with closing(connect("agent")) as db, transaction(db, write=True):
            _project_steps(db, conversation, "root", turn(step))
        id = reasoning_id("root", "t1", 0)
        (row,) = [m for m in (await service.snapshot())["messages"] if m["id"] == id]
        assert row["role"] == "reasoning" and row["tool"] is None
        assert row["reasoning"] == {"provider_summary": True, "clipped": True}
        assert row["text"] == ("zebra " * 46).rstrip() + "…", "cut at a space"
        async with client:
            found = await within(client.get(f"/agent/api/main/steps/{id}"))
            assert found.json() == {
                "text": "zebra " * 100 + "token=[redacted]",
                "provider_summary": True,
            }
            hits = await within(client.get("/agent/api/main/search?q=zebra"))
            assert hits.json() == {"results": []}, "reasoning stays out of search"

    asyncio.run(check())


def test_a_host_event_search_hit_is_its_whole_stored_text():
    """An excerpt can cut a host event's JSON anywhere, so the web could not
    show its human line: a host row's hit is its whole stored text, marked;
    every other row stays an excerpt."""

    async def check():
        main, _, client, _ = await mounted()
        conversation = main.conversation_id
        filler = "lorem " * 60
        receipt = await main.enqueue_host_event(
            "watch_hit",
            {"event": {"title": f"zebra crossing {filler}"}, "watcher": {"name": "w"}},
            "watch:zebra",
        )
        ((stored,),) = [
            tuple(row.values())
            for row in rows(
                "SELECT text FROM main_thread_events WHERE delivery_id=?",
                (receipt.delivery_id,),
            )
        ]
        web = f"{filler} zebra {filler}"
        with closing(connect("agent")) as db, transaction(db, write=True):
            for id, text, delivery in (
                ("host-row", stored, receipt.delivery_id),
                ("web-row", web, "web-delivery"),
            ):
                _project_message(
                    db, conversation, message(id, "user", text, delivery_id=delivery)
                )
        async with client:
            hits = await within(client.get("/agent/api/main/search?q=zebra"))
        found = {hit["message_id"]: hit["snippet"] for hit in hits.json()["results"]}
        assert "".join(part["text"] for part in found["host-row"]) == stored
        assert {"text": "zebra", "hit": True} in found["host-row"]
        excerpt = "".join(part["text"] for part in found["web-row"])
        assert excerpt != web and "…" in excerpt, "other rows stay excerpts"

    asyncio.run(check())


def test_live_reasoning_frames_resume_after_last_event_id():
    async def check():
        _, service, _, _ = await mounted()
        cursor = (await service.snapshot())["last_event_id"]
        for frame in (START, thinking("first words "), {"event": "agent_end"}):
            await service.runner._publish_live("root", "s-1", frame)
        resumed = service.events(cursor)
        frame = await within(anext(resumed))
        assert frame.split("\n")[1] == "event: reasoning"
        view = json.loads(frame.split("\n")[2].removeprefix("data: "))
        assert view == {
            "id": reasoning_id("root", "t1", 0),
            "text": "first words",
            "replace": True,
            "provider_summary": True,
        }

    asyncio.run(check())
