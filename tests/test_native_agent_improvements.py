"""NM-265 S1: correction ledger, audited `improvement.record` tool, active-event
proof, idempotency, secret/size rejection, iMessage isolation, and retention."""

import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT
from nm_svc_agent import improvement_tools, improvements, message_tool, redaction
from nm_svc_agent.improvement_tools import ACTIONS, RECORD
from nm_svc_agent.improvements import ActiveEvent, ImprovementError
from nm_svc_agent.main_thread import MainThread, ReplayTurn
from nm_svc_agent.registry import RegistryError
from nm_svc_agent.steps import Call
from nm_svc_agent.tools import MCP_PATH, NM_DESCRIBE, NM_WRITE, Tools
from test_native_agent_imessage import Clock, setup, within
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows
from test_native_agent_media import drain, project, runner_for_writes, running


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    improvements.initialize()


async def inbound_text(adapter, linq, clock, n, text):
    clock.advance(minutes=1)
    linq.inbound(n, text, at=clock())
    await adapter.poll()
    return rows("SELECT id FROM main_thread_events ORDER BY seq")[-1]["id"]


def observation(**overrides):
    return {
        "source": "operator_correction",
        "area": "code",
        "summary": "Used the branch name instead of the reviewed head commit.",
        "expected": "Always reference the exact reviewed commit SHA when asking to merge.",
        "severity": "high",
        "class_key": "merge.use-reviewed-head",
    } | overrides


async def call_record(service, **overrides):
    validated = ACTIONS[RECORD].prepare(observation(**overrides))
    return await runner_for_writes(service)._mutate(validated, ["h"])


def mcp_call(client, tool, arguments):
    frame = {
        "id": 1,
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    response = client.post(MCP_PATH, json=frame)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


def test_record_refuses_fabricated_active_event():
    asyncio.run(within(setup()))  # Initialize the real main-thread tables.
    fabricated = ActiveEvent(
        event_id="does-not-exist",
        channel="web",
        sent_at="2026-01-01T00:00:00+00:00",
        state="running",
    )
    error = None
    try:
        improvements.record(observation(), fabricated)
    except ImprovementError as exc:
        error = exc.code

    assert (error, len(improvements.list_corrections())) == ("no_active_event", 0)


def test_web_and_imessage_operator_corrections_bind_active_event_and_dedupe(
    monkeypatch, caplog
):
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    caplog.set_level(logging.DEBUG)

    async def check():
        clock = Clock()
        main, service, adapter, linq, _ = await setup(clock=clock)

        # Active web event creates one confirmed row bound to that event.
        web_receipt = await main.enqueue(
            replace(
                web_event("w1"),
                text="SENTINEL-RAW-WEB-TRANSCRIPT never do that again",
            )
        )
        await running(main, web_receipt.id)
        first = await call_record(service)
        assert first["id"] == "COR-001"
        assert first["seq"] == 1
        assert first["source"] == "operator_correction"
        assert first["confirmed"] is True
        assert first["actor"] == "operator"
        assert first["channel"] == "web"
        assert first["event_id"] == web_receipt.id
        assert first["state"] == "pending"
        assert "summary" not in first and "expected" not in first

        # Retry on the same (event_id, class_key) is idempotent and returns the same id.
        retry = await call_record(
            service,
            summary="Different wording for the same event and class key.",
            severity="low",
        )
        assert retry == first
        assert len(improvements.list_corrections()) == 1

        # Distinct class_key on the same event creates a new id.
        second = await call_record(service, class_key="web.keep-replies-brief")
        assert second["id"] == "COR-002"
        assert second["event_id"] == web_receipt.id
        assert len(improvements.list_corrections()) == 2

        # Finish web event, then run an active iMessage event.
        await project(main, web_receipt.id, (("r1", "understood"),), ())
        text_id = await inbound_text(
            adapter, linq, clock, 1, "SENTINEL-RAW-TEXT-TRANSCRIPT use the sha"
        )
        await running(main, text_id)
        texted = await call_record(service)
        assert texted["id"] == "COR-003"
        assert texted["confirmed"] is True
        assert texted["actor"] == "operator"
        assert texted["channel"] == "imessage"
        assert texted["event_id"] == text_id
        # Retrying on the same iMessage event returns the same id.
        assert await call_record(service) == texted

        stored = improvements.get_correction("COR-001")
        assert stored is not None
        assert stored.summary == observation()["summary"]
        assert stored.expected == observation()["expected"]
        assert stored.confirmed is True
        assert stored.actor == "operator"

        # Raw transcript text is never stored in improvement_corrections or audit.
        all_rows = rows("SELECT * FROM improvement_corrections ORDER BY id")
        assert len(all_rows) == 3
        serialized = json.dumps(all_rows)
        assert "SENTINEL-RAW-WEB-TRANSCRIPT" not in serialized
        assert "SENTINEL-RAW-TEXT-TRANSCRIPT" not in serialized

        audit = rows("SELECT type,tool,summary,result FROM audit_events ORDER BY rowid")
        assert len(audit) == 10  # 5 calls x (dispatched, result)
        assert all(row["tool"] == RECORD for row in audit)
        assert [row["type"] for row in audit] == ["dispatched", "result"] * 5
        assert [row["result"] for row in audit] == [None, "done"] * 5
        assert all(
            "SENTINEL" not in row["summary"]
            and "branch name" not in row["summary"]
            and "reviewed commit" not in row["summary"]
            for row in audit
        )

    asyncio.run(within(check()))
    assert "SENTINEL-RAW-WEB-TRANSCRIPT" not in caplog.text
    assert "SENTINEL-RAW-TEXT-TRANSCRIPT" not in caplog.text


async def claim_event(main, adapter, linq, clock, channel):
    if channel == "imessage":
        event_id = await inbound_text(adapter, linq, clock, 1, "test correction")
    elif channel == "host":
        event_id = (
            await main.enqueue_host_event("watch_hit", {"event": {"id": 1}}, "watch:1")
        ).id
    else:
        event_id = (await main.enqueue(web_event("provenance"))).id
    delivery = await main.claim_next()
    assert delivery.id == event_id and delivery.state == "dispatching"
    if channel == "relay":
        # S1 has no relay admission. Exercise the ledger's relay policy with a
        # synthetic row in the isolated main-thread DB, not a production route.
        with closing(connect("agent")) as db, db:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute(
                "UPDATE main_thread_events SET channel='relay' WHERE id=?", (event_id,)
            )
        delivery = await main.active()
    return delivery


@pytest.mark.parametrize(
    "channel,source,confirmed",
    [
        ("web", "operator_correction", True),
        ("imessage", "operator_correction", True),
        ("host", "self_observed", False),
        ("web", "self_observed", False),
        ("imessage", "self_observed", False),
        ("relay", "self_observed", False),
    ],
)
def test_record_uses_db_provenance_and_dedupes_after_reopen(channel, source, confirmed):
    async def check():
        main, service, adapter, linq, clock = await setup()
        active = await claim_event(main, adapter, linq, clock, channel)
        # Wrong (and malformed) snapshot fields must not be used even to refuse.
        snapshot = ActiveEvent(
            active.id, "untrusted", "not-a-date", "untrusted", "completed"
        )
        stored = improvements.record(observation(source=source), snapshot)
        assert stored.public_id == "COR-001"
        assert (stored.event_id, stored.channel, stored.event_at) == (
            active.id,
            channel,
            datetime.fromisoformat(active.sent_at).isoformat(timespec="microseconds"),
        )
        assert (stored.source, stored.confirmed, stored.actor) == (
            source,
            confirmed,
            "operator" if confirmed else "agent",
        )
        assert (
            await call_record(
                service, source=source, summary="Same class, new wording."
            )
            == stored.receipt()
        )

        # Startup against the persisted DB does not reset idempotency.
        improvements.initialize()
        reopened = await MainThread.open()
        await reopened.transition(active.id, "running")
        assert (
            improvements.record(observation(source=source), await reopened.active())
            == stored
        )
        assert improvements.list_corrections() == [stored]

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    "channel,source,error",
    [
        ("host", "operator_correction", "not_operator_event"),
        ("relay", "operator_correction", "not_operator_event"),
        (None, "operator_correction", "no_active_event"),
        (None, "self_observed", "no_active_event"),
    ],
)
def test_record_refusals_write_nothing_and_audit(channel, source, error):
    async def check():
        main, service, adapter, linq, clock = await setup()
        active = None
        if channel is not None:
            delivery = await claim_event(main, adapter, linq, clock, channel)
            active = replace(delivery, channel="web")
        with pytest.raises(ImprovementError) as raised:
            improvements.record(observation(source=source), active)
        assert raised.value.code == error
        for _ in range(2):
            assert (await call_record(service, source=source))["error"] == error
        assert improvements.list_corrections() == []
        assert (
            rows("SELECT type,tool,result FROM audit_events ORDER BY rowid")
            == [
                {"type": "dispatched", "tool": RECORD, "result": None},
                {"type": "result", "tool": RECORD, "result": "failed"},
            ]
            * 2
        )

    asyncio.run(within(check()))


@pytest.mark.parametrize("source", ["operator_correction", "self_observed"])
def test_record_refuses_completed_event_even_on_duplicate(source):
    async def check():
        main, _, adapter, linq, clock = await setup()
        active = await claim_event(main, adapter, linq, clock, "web")
        await running(main, active.id)
        stored = improvements.record(observation(source=source), active)
        await project(main, active.id, (("r1", "done"),), ())
        assert await main.active() is None
        for params in (
            observation(source=source),
            observation(source=source, class_key="after-complete"),
        ):
            with pytest.raises(ImprovementError) as raised:
                improvements.record(params, active)
            assert raised.value.code == "no_active_event"
        assert improvements.list_corrections() == [stored]

    asyncio.run(within(check()))


def test_correction_provenance_is_non_null():
    # Schema enforces NOT NULL on event_id directly at the SQLite layer.
    with closing(connect("agent")) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute(
            """INSERT INTO improvement_corrections (
                public_id, source, event_id, channel, event_at, actor,
                area, severity, class_key, summary, expected,
                confirmed, state, created_at, terminal_at
            ) VALUES (
                'COR-999', 'self_observed', NULL, 'host', '2026-12-21T00:00:00+00:00',
                'agent', 'code', 'low', 'schema.null-event', 's', 'e',
                0, 'pending', '2026-12-21T00:00:00+00:00', NULL
            )"""
        )


def test_cancelled_correction_effect_is_audited_unknown(monkeypatch):
    dispatched = {"type": "dispatched", "tool": RECORD, "result": None}

    def cancelled_record(*args):
        assert rows("SELECT type,tool,result FROM audit_events ORDER BY rowid") == [
            dispatched
        ]
        raise asyncio.CancelledError

    async def check():
        main, service, adapter, linq, clock = await setup()
        await claim_event(main, adapter, linq, clock, "web")
        monkeypatch.setattr(improvements, "record", cancelled_record)
        with pytest.raises(asyncio.CancelledError):
            await call_record(service)
        assert rows("SELECT type,tool,result FROM audit_events ORDER BY rowid") == [
            dispatched,
            {"type": "result", "tool": RECORD, "result": "unknown"},
        ]
        assert improvements.list_corrections() == []

    asyncio.run(within(check()))


def test_secret_like_and_oversized_inputs_write_nothing_and_audit(monkeypatch, caplog):
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    monkeypatch.setattr(redaction, "_private", ["SUPERSECRETENVVALUE99"])
    caplog.set_level(logging.DEBUG)

    async def check():
        main, service, _adapter, _linq, _clock = await setup()
        web_receipt = await main.enqueue(web_event("w-sec"))
        await running(main, web_receipt.id)

        secrets = [
            {"summary": "Leaked sk-1234567890abcdef1234 in output."},
            {"expected": "Never print ghp_12345678901234567890 in logs."},
            {"summary": "Used api_key=mytopsecret123 in command."},
            {"expected": "Do not text +15555550199 directly."},
            {"summary": "Saw SUPERSECRETENVVALUE99 in reply."},
            {"summary": "Split sk-\u200b1234567890abcdef1234 with invisible char."},
            {"summary": "-----BEGIN RSA PRIVATE KEY-----\nabcdef"},
            {"class_key": "ghp_12345678901234567890"},
        ]
        for case in secrets:
            res = await call_record(service, **case)
            assert res["error"] == "secret_detected", case
            for leaked in (
                "sk-1234567890abcdef1234",
                "ghp_12345678901234567890",
                "mytopsecret123",
                "+15555550199",
                "SUPERSECRETENVVALUE99",
                "PRIVATE KEY",
            ):
                assert leaked not in res.get("detail", "")

        oversized = [
            {"summary": "a" * (improvements.MAX_SUMMARY_CHARS + 1)},
            {"expected": "b" * (improvements.MAX_EXPECTED_CHARS + 1)},
            {"class_key": "k" * (improvements.MAX_CLASS_KEY_CHARS + 1)},
        ]
        for case in oversized:
            res = await call_record(service, **case)
            assert res["error"] == "field_too_large", case

        malformed = [
            {"summary": "   \t\n  "},
            {"expected": "bad\x00control"},
            {"class_key": "UpperCaseNotAllowed"},
            {"class_key": "has spaces"},
        ]
        for case in malformed:
            res = await call_record(service, **case)
            assert res["error"] == "invalid_params", case

        # Nothing was written to the ledger.
        assert rows("SELECT * FROM improvement_corrections") == []

        # Record one valid item, then verify an invalid retry with the same
        # (event_id, class_key) is still rejected rather than returning the row.
        created = await call_record(service)
        assert created["id"] == "COR-001"
        bad_retry = await call_record(
            service, summary="Contains sk-1234567890abcdef1234"
        )
        assert bad_retry["error"] == "secret_detected"
        assert len(rows("SELECT * FROM improvement_corrections")) == 1

        # Audit recorded dispatched + failed for every refusal, and leaked no secrets.
        audit = rows("SELECT type,tool,summary,result FROM audit_events ORDER BY rowid")
        total_calls = len(secrets) + len(oversized) + len(malformed) + 2
        assert len(audit) == total_calls * 2
        audit_text = json.dumps(audit)
        for leaked in (
            "sk-1234567890abcdef1234",
            "ghp_12345678901234567890",
            "mytopsecret123",
            "+15555550199",
            "SUPERSECRETENVVALUE99",
        ):
            assert leaked not in audit_text

    asyncio.run(within(check()))
    for leaked in (
        "sk-1234567890abcdef1234",
        "ghp_12345678901234567890",
        "mytopsecret123",
        "+15555550199",
        "SUPERSECRETENVVALUE99",
    ):
        assert leaked not in caplog.text


def test_mcp_describe_forbids_host_fields_and_maps_error_messages():
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})

    async def deliveries():
        main, _, adapter, linq, clock = await setup()
        web = await claim_event(main, adapter, linq, clock, "web")
        await running(main, web.id)
        web = await main.active()
        # Use a separate queued event and make it active only after web completes.
        host = await main.enqueue_host_event(
            "watch_hit", {"event": {"id": 1}}, "watch:1"
        )
        return main, web, host.id

    main, web, host_id = asyncio.run(within(deliveries()))
    current = {"active": web}
    dispatched = []

    async def mutate(validated, headers):
        dispatched.append(validated.name)
        assert isinstance(validated, improvement_tools.ImprovementWrite)
        return await asyncio.to_thread(validated.run, current["active"])

    headers = tools.begin_main("c", mutate)[0]["headers"]
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)
    with TestClient(app, headers=headers) as client:
        is_err, described = mcp_call(client, NM_DESCRIBE, {"name": RECORD})
        assert is_err is False
        assert described["name"] == RECORD and described["kind"] == "write"
        schema = described["params_schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == {
            "source",
            "area",
            "summary",
            "expected",
            "severity",
            "class_key",
        }
        assert not (
            {"event_id", "channel", "actor", "confirmed", "raw_text", "transcript"}
            & set(schema["properties"])
        )

        # Forged host/transcript fields are rejected before dispatch.
        for forged in (
            {"event_id": "forged"},
            {"channel": "web"},
            {"actor": "operator"},
            {"confirmed": True},
            {"transcript": "raw"},
        ):
            is_err, body = mcp_call(
                client, NM_WRITE, {"action": RECORD, "params": observation(**forged)}
            )
            assert is_err is True
            assert body["error"]["code"] == "invalid_params"
        assert dispatched == []

        # Valid call over MCP succeeds.
        is_err, body = mcp_call(
            client, NM_WRITE, {"action": RECORD, "params": observation()}
        )
        assert is_err is False
        assert body["ok"] is True
        assert body["receipt"]["id"] == "COR-001"
        assert body["receipt"]["confirmed"] is True

        # Secret and oversized refusals return clear mapped error messages.
        is_err, body = mcp_call(
            client,
            NM_WRITE,
            {
                "action": RECORD,
                "params": observation(summary="token=abcdef123456"),
            },
        )
        assert is_err is True
        assert body["error"]["code"] == "secret_detected"
        assert "secret-like" in body["error"]["message"]

        is_err, body = mcp_call(
            client,
            NM_WRITE,
            {
                "action": RECORD,
                "params": observation(
                    summary="x" * (improvements.MAX_SUMMARY_CHARS + 1)
                ),
            },
        )
        assert is_err is True
        assert body["error"]["code"] == "field_too_large"
        assert "exceeds the allowed length" in body["error"]["message"]

        # Host event cannot create an operator correction over MCP.
        async def activate_host():
            await project(main, web.id, (("r1", "done"),), ())
            await running(main, host_id)
            return await main.active()

        current["active"] = asyncio.run(within(activate_host()))
        is_err, body = mcp_call(
            client, NM_WRITE, {"action": RECORD, "params": observation()}
        )
        assert is_err is True
        assert body["error"]["code"] == "not_operator_event"
        assert "web or iMessage" in body["error"]["message"]

        # No active event refuses self_observed over MCP as well.
        current["active"] = None
        is_err, body = mcp_call(
            client,
            NM_WRITE,
            {"action": RECORD, "params": observation(source="self_observed")},
        )
        assert is_err is True
        assert body["error"]["code"] == "no_active_event"
        assert "no event is active" in body["error"]["message"]

    with pytest.raises(RegistryError) as raised:
        ACTIONS[RECORD].prepare(observation(source="forged_source"))
    assert raised.value.code == "invalid_params" and raised.value.name == RECORD


def test_imessage_correction_turn_preserves_message_only_delivery_and_notice(
    monkeypatch,
):
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def check():
        clock = Clock()
        main, service, adapter, linq, _ = await setup(clock=clock)

        # Turn 1: operator texts a correction; agent records it AND calls message().
        ev1 = await inbound_text(adapter, linq, clock, 1, "use the exact sha")
        await running(main, ev1)
        rec1 = await call_record(service)
        assert rec1["confirmed"] is True and rec1["event_id"] == ev1
        msg = await runner_for_writes(service)._mutate(
            message_tool.prepare({"text": "got it, i will use the exact sha."}), ["h"]
        )
        steps1 = (
            Call(
                0,
                "rec-1",
                "nm__nm_write",
                {"action": RECORD, "params": observation()},
                False,
                "done",
                {"content": json.dumps({"ok": True, "receipt": rec1})},
            ),
            Call(
                0,
                "msg-1",
                "nm__message",
                {"text": "got it, i will use the exact sha."},
                False,
                "done",
                {"content": json.dumps({"ok": True, "receipt": msg})},
            ),
        )
        await project(main, ev1, (("r1", "web-only assistant reply"),), steps1)
        await drain(adapter, clock)
        assert linq.texts() == ["got it, i will use the exact sha."]
        assert rows("SELECT * FROM main_thread_events WHERE channel='host'") == [], (
            "no reminder notice when message() was called"
        )

        # Turn 2: operator texts a correction; agent records it WITHOUT message().
        # Existing no-message notice behavior must remain unchanged.
        ev2 = await inbound_text(adapter, linq, clock, 2, "stop using markdown")
        await running(main, ev2)
        rec2 = await call_record(service, class_key="imessage.no-markdown")
        assert rec2["confirmed"] is True and rec2["event_id"] == ev2
        steps2 = (
            Call(
                0,
                "rec-2",
                "nm__nm_write",
                {
                    "action": RECORD,
                    "params": observation(class_key="imessage.no-markdown"),
                },
                False,
                "done",
                {"content": json.dumps({"ok": True, "receipt": rec2})},
            ),
        )
        delivery2 = rows(
            "SELECT delivery_id FROM main_thread_events WHERE id=?", (ev2,)
        )[0]["delivery_id"]
        turn2 = ReplayTurn(
            f"t-{ev2}",
            "completed",
            delivery2,
            (("r2", "answered on web only"),),
            steps=steps2,
        )
        await main.project("root", f"t-{ev1}", [turn2], turn2.id)
        await drain(adapter, clock)
        assert linq.texts() == ["got it, i will use the exact sha."]
        notices = rows(
            "SELECT external_message_id, state FROM main_thread_events WHERE channel='host'"
        )
        assert notices == [{"external_message_id": f"notice:{ev2}", "state": "queued"}]

    asyncio.run(within(check()))


def test_retention_keeps_pending_and_active_evidence_and_prunes_old_terminal_only(
    caplog,
):
    caplog.set_level(logging.INFO)
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    old_created = now - timedelta(days=500)

    main, *_ = asyncio.run(within(setup()))

    def make(key, created_at):
        async def check():
            event = await main.enqueue(replace(web_event(key), sent_at=created_at))
            await running(main, event.id)
            stored = improvements.record(
                observation(class_key=key, summary=f"PRIVATE-SUMMARY-{key}"),
                await main.active(),
                at=created_at,
            )
            await main.transition(event.id, "completed", "completed")
            return stored

        return asyncio.run(within(check()))

    pending_old = make("pending-old", old_created)
    linked_old = make("linked-old", old_created)
    resolved_recent = make("resolved-recent", old_created)
    dismissed_boundary = make("dismissed-boundary", old_created)
    resolved_expired = make("resolved-expired", old_created)
    dismissed_expired = make("dismissed-expired", old_created)

    improvements.transition_correction(linked_old.public_id, "linked")
    improvements.transition_correction(
        resolved_recent.public_id, "resolved", at=now - timedelta(days=100)
    )
    improvements.transition_correction(
        dismissed_boundary.public_id,
        "dismissed",
        at=now - improvements.CORRECTION_RETENTION,
    )
    improvements.transition_correction(
        resolved_expired.public_id, "resolved", at=now - timedelta(days=366)
    )
    improvements.transition_correction(
        dismissed_expired.public_id, "dismissed", at=now - timedelta(days=400)
    )

    pruned = improvements.prune(at=now)
    assert pruned == 2

    remaining = {c.public_id for c in improvements.list_corrections()}
    assert remaining == {
        pending_old.public_id,
        linked_old.public_id,
        resolved_recent.public_id,
        dismissed_boundary.public_id,
    }
    assert improvements.get_correction(resolved_expired.public_id) is None
    assert improvements.get_correction(dismissed_expired.public_id) is None

    # Public ids are never reused after pruning.
    after = make("after-prune", now)
    assert after.id > dismissed_expired.id
    assert after.public_id == f"COR-{after.id:03d}"

    # Startup initialize() prunes eligible terminal history and logs counts only.
    improvements.transition_correction(
        resolved_recent.public_id, "resolved", at=now - timedelta(days=366)
    )
    assert improvements.initialize(at=now) == 1
    assert improvements.get_correction(resolved_recent.public_id) is None
    assert "PRIVATE-SUMMARY" not in caplog.text


def test_read_api_filters_bounds_and_inert_approval_command(caplog):
    from nm_svc_agent.main_api import router
    from nm_svc_agent.registry import PROFILES, Registry, _project

    caplog.set_level(logging.DEBUG)
    now = "2026-12-21T12:00:00+00:00"
    main, *_ = asyncio.run(within(setup()))

    async def seed_correction(key: str, *, source: str = "operator_correction"):
        ev = await main.enqueue(
            replace(
                web_event(key),
                text=f"RAW-TRANSCRIPT-SENTINEL-{key}",
            )
        )
        await running(main, ev.id)
        row = improvements.record(
            observation(source=source, class_key=key, summary=f"Summary {key}"),
            await main.active(),
        )
        await main.transition(ev.id, "completed", "completed")
        return row

    c1 = asyncio.run(within(seed_correction("c-one")))
    c2 = asyncio.run(within(seed_correction("c-two", source="self_observed")))

    big_doc = "\n".join(f"line-{i:04d}-utf8-é" for i in range(1200))
    with closing(connect("agent")) as db, db:
        cur1 = db.execute(
            """INSERT INTO improvement_proposals (
                public_id, revision, state, target_kind, target_name, title,
                rationale, expected_benefit, before_document, after_document,
                diff, base_revision, content_hash, risk, risk_notes,
                checks_json, privacy_check, rollback_plan, approval_command,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "IMP-001",
                2,
                "pending",
                "skill",
                "code-review",
                "Check reviewed head before merge",
                "Repeated merge requests used branch names.",
                "Prevent stale head merges.",
                "line 1\n" + big_doc,
                "line 1 changed\n" + big_doc,
                None,
                "rev-1",
                "hash-1",
                "medium",
                "Touches review skill only.",
                json.dumps(["uv run pytest tests/test_native_agent_improvements.py"]),
                "passed",
                "Restore rev-1 via rollback.",
                "approve IMP-001 r2",
                now,
                now,
            ),
        )
        p1 = cur1.lastrowid
        cur2 = db.execute(
            """INSERT INTO improvement_proposals (
                public_id, revision, state, target_kind, target_name, title,
                rationale, expected_benefit, before_document, after_document,
                diff, base_revision, content_hash, risk, risk_notes,
                checks_json, privacy_check, rollback_plan, approval_command,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "IMP-002",
                1,
                "applied",
                "code",
                "services/agent",
                "Reject secret approval command pass-through",
                "Ensure inert commands never synthesize or leak secrets.",
                "Safe review rendering.",
                None,
                "Code brief body",
                None,
                None,
                "hash-2",
                "low",
                "",
                "not-json",
                "passed",
                "Revert PR.",
                "approve sk-1234567890abcdef1234",
                now,
                now,
            ),
        )
        p2 = cur2.lastrowid
        db.execute(
            """INSERT INTO improvement_proposal_evidence (
                proposal_id, proposal_revision, correction_id
            ) VALUES (?, ?, ?), (?, ?, ?)""",
            (p1, 2, c1.id, p1, 2, c2.id),
        )
        bcur = db.execute(
            """INSERT INTO improvement_batches (
                public_id, slot, trigger_kind, activity_event_id,
                main_event_id, delivery_state, summary, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "BAT-001",
                "2026-W51",
                "scheduled",
                42,
                "host-ev-1",
                "sent",
                "Weekly review batch",
                now,
            ),
        )
        bid = bcur.lastrowid
        db.execute(
            """INSERT INTO improvement_batch_items (
                batch_id, position, proposal_id, proposal_revision
            ) VALUES (?, ?, ?, ?)""",
            (bid, 1, p1, 2),
        )
        db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, operator_event_id,
                from_state, to_state, pr_number, pr_url, pr_head_sha,
                review_verdict, ci_state, head_changed_after_review,
                activation_scope, audit_id, result, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                p1,
                2,
                "agent",
                None,
                "pending",
                "review_ready",
                123,
                "https://github.com/neenmachinery/neenmachine/pull/123",
                "abcdef1234567890",
                "pass",
                "green",
                0,
                "next_turn",
                "aud-1",
                "done",
                "Prepared for review.",
                now,
            ),
        )

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        # List with filters & bounded pagination
        page1 = client.get("/agent/api/improvements?limit=1").json()
        assert len(page1["proposals"]) == 1
        assert page1["proposals"][0]["id"] == "IMP-002"
        assert page1["proposals"][0]["approval_command"] is None  # secret dropped
        assert page1["counts"] == {
            "all": 2,
            "pending": 1,
            "applied": 1,
            "failed": 0,
            "rolled_back": 0,
            "dismissed": 0,
        }
        assert page1["next_before"] == p2

        page2 = client.get(
            f"/agent/api/improvements?limit=1&before={page1['next_before']}"
        ).json()
        assert [row["id"] for row in page2["proposals"]] == ["IMP-001"]
        assert page2["next_before"] is None

        pending_only = client.get("/agent/api/improvements?state=pending").json()
        assert [row["id"] for row in pending_only["proposals"]] == ["IMP-001"]

        # Proposal detail: bounded UTF-8 truncation, computed diff, evidence, batch, PR, transitions
        detail = client.get("/agent/api/improvements/proposals/IMP-001").json()
        assert detail["id"] == "IMP-001"
        assert detail["approval_command"] == "approve IMP-001 r2"
        assert detail["before_truncated"] is True
        assert detail["after_truncated"] is True
        assert (
            len(detail["before_document"].encode("utf-8"))
            <= improvements.MAX_DOCUMENT_BYTES
        )
        assert (
            detail["diff"]
            and "-line 1" in detail["diff"]
            and "+line 1 changed" in detail["diff"]
        )
        assert [e["id"] for e in detail["evidence"]] == [c2.public_id, c1.public_id]
        assert detail["batch"]["id"] == "BAT-001"
        assert detail["pr"]["number"] == 123
        assert detail["pr"]["review_verdict"] == "pass"
        assert len(detail["transitions"]) == 1
        assert "RAW-TRANSCRIPT-SENTINEL" not in json.dumps(detail)

        # Malformed checks_json degrades safely and NULL/secret approval_command is never synthesized
        detail2 = client.get("/agent/api/improvements/proposals/IMP-002").json()
        assert detail2["checks"] == []
        assert detail2["approval_command"] is None

        # Batches and corrections endpoints
        batch = client.get("/agent/api/improvements/batches/current").json()
        assert batch["id"] == "BAT-001"
        assert batch["items"][0]["proposal_id"] == "IMP-001"
        assert client.get("/agent/api/improvements/batches/2026-W51").json() == batch

        corr = client.get(
            "/agent/api/improvements/corrections?source=operator_correction"
        ).json()
        assert [row["id"] for row in corr["corrections"]] == [c1.public_id]
        assert corr["corrections"][0]["linked_proposals"] == ["IMP-001"]
        assert "RAW-TRANSCRIPT-SENTINEL" not in json.dumps(corr)

        # Validation & 404 & no mutation routes
        assert client.get("/agent/api/improvements?state=bogus").status_code == 422
        assert (
            client.get("/agent/api/improvements/proposals/COR-001").status_code == 422
        )
        assert (
            client.get("/agent/api/improvements/proposals/IMP-999").status_code == 404
        )
        assert client.get("/agent/api/improvements/batches/BAT-999").status_code == 404
        assert client.post("/agent/api/improvements", json={}).status_code in (404, 405)
        assert client.post(
            "/agent/api/improvements/proposals/IMP-001/approve", json={}
        ).status_code in (404, 405)

        # Registry projection keeps named fields and drops unknown/private ones
        manifests = {m.name: m for m in discover(REPO_ROOT)}
        Registry(manifests)
        projected = _project(
            detail | {"raw_transcript": "leaked", "author": "private"},
            fields=PROFILES["agent"],
        )
        assert "raw_transcript" not in projected and "author" not in projected
        assert projected["id"] == "IMP-001" and projected["pr"]["number"] == 123

    assert "RAW-TRANSCRIPT-SENTINEL" not in caplog.text
    assert "sk-1234567890abcdef1234" not in caplog.text
