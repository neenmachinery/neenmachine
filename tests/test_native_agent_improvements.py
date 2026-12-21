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
from nm_svc_agent.main_thread import ReplayTurn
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


def test_host_relay_and_no_active_event_cannot_record_operator_corrections(monkeypatch):
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def check():
        main, service, _adapter, _linq, _clock = await setup()

        # No active event (idle / wake / relay turn).
        idle = await call_record(service)
        assert idle["error"] == "no_active_event"

        # Active host event cannot record an operator correction.
        host_receipt = await main.enqueue_host_event(
            "watch_hit", {"watcher": "alerts", "event": {"id": 1}}, "watch:1"
        )
        await running(main, host_receipt.id)
        from_host = await call_record(service)
        assert from_host["error"] == "not_operator_event"

        # Even if a caller claims channel="web" for a host event id, verify_active
        # checks main_thread_events and refuses it.
        spoofed_host = ActiveEvent(
            event_id=host_receipt.id,
            channel="web",
            sent_at=datetime.now(UTC).isoformat(),
            actor="operator",
            state="running",
        )
        with pytest.raises(ImprovementError) as spoof_exc:
            improvements.record(observation(), spoofed_host, verify_active=True)
        assert spoof_exc.value.code == "not_operator_event"

        # Self-observed records ARE allowed during host turns, visibly unconfirmed,
        # and idempotent on (event_id, class_key).
        self_host = await call_record(
            service,
            source="self_observed",
            area="workflow",
            class_key="watch.duplicate-check",
        )
        assert self_host["id"] == "COR-001"
        assert self_host["source"] == "self_observed"
        assert self_host["confirmed"] is False
        assert self_host["actor"] == "agent"
        assert self_host["channel"] == "host"
        assert self_host["event_id"] == host_receipt.id
        assert (
            await call_record(
                service,
                source="self_observed",
                area="workflow",
                class_key="watch.duplicate-check",
            )
            == self_host
        )
        assert len(rows("SELECT * FROM improvement_corrections")) == 1

        # Complete the host event: verify_active refuses a stale completed Delivery
        # even if a caller passes a Delivery snapshot from before completion.
        stale_delivery = await main.active()
        assert stale_delivery is not None
        await project(main, host_receipt.id, (("r1", "done"),), ())
        assert await main.active() is None
        with pytest.raises(ImprovementError) as stale_exc:
            improvements.record(
                observation(source="self_observed", class_key="after-complete"),
                stale_delivery,
                verify_active=True,
            )
        assert stale_exc.value.code == "no_active_event"

        # Self-observed with no active event is refused without writing.
        self_idle = await call_record(
            service,
            source="self_observed",
            area="skill",
            class_key="wake.missed-check",
        )
        assert self_idle.get("error") == "no_active_event"

        # Relay active event cannot record an operator correction.
        relay_event = ActiveEvent(
            event_id="relay-msg-1",
            channel="relay",
            sent_at=datetime.now(UTC).isoformat(),
            actor="relay",
            state="running",
        )
        with pytest.raises(ImprovementError) as relay_exc:
            improvements.record(observation(), relay_event)
        assert relay_exc.value.code == "not_operator_event"

        # Non-running active event cannot record an operator correction.
        completed_web = ActiveEvent(
            event_id="web-done-1",
            channel="web",
            sent_at=datetime.now(UTC).isoformat(),
            actor="operator",
            state="completed",
        )
        with pytest.raises(ImprovementError) as done_exc:
            improvements.record(observation(), completed_web)
        assert done_exc.value.code == "no_active_event"

        # Only the one active-host self-observed record was written.
        stored = improvements.list_corrections()
        assert [c.public_id for c in stored] == ["COR-001"]
        assert all(not c.confirmed and c.actor == "agent" for c in stored)

        # Every _mutate call recorded dispatched + result audit rows.
        audit = rows("SELECT type,tool,result FROM audit_events ORDER BY rowid")
        assert [(a["type"], a["tool"], a["result"]) for a in audit] == [
            ("dispatched", RECORD, None),
            ("result", RECORD, "failed"),
            ("dispatched", RECORD, None),
            ("result", RECORD, "failed"),
            ("dispatched", RECORD, None),
            ("result", RECORD, "done"),
            ("dispatched", RECORD, None),
            ("result", RECORD, "done"),
            ("dispatched", RECORD, None),
            ("result", RECORD, "failed"),
        ]

    asyncio.run(within(check()))


def test_self_observed_requires_active_event_and_dedupes_on_host_web_imessage(
    monkeypatch,
):
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def check():
        clock = Clock()
        main, service, adapter, linq, _ = await setup(clock=clock)

        # Two identical no-active-event self_observed calls must both be refused
        # without writing any rows (no NULL event_id duplicate COR-001/COR-002).
        idle_first = await call_record(
            service,
            source="self_observed",
            area="skill",
            class_key="wake.missed-check",
        )
        assert idle_first.get("error") == "no_active_event"
        idle_second = await call_record(
            service,
            source="self_observed",
            area="skill",
            class_key="wake.missed-check",
        )
        assert idle_second.get("error") == "no_active_event"
        with pytest.raises(ImprovementError) as direct_idle_exc:
            improvements.record(
                observation(source="self_observed", class_key="wake.missed-check"),
                None,
            )
        assert direct_idle_exc.value.code == "no_active_event"
        assert rows("SELECT * FROM improvement_corrections") == []

        audit = rows("SELECT type,tool,result FROM audit_events ORDER BY rowid")
        assert [(a["type"], a["tool"], a["result"]) for a in audit] == [
            ("dispatched", RECORD, None),
            ("result", RECORD, "failed"),
            ("dispatched", RECORD, None),
            ("result", RECORD, "failed"),
        ]

        # Active host event: allowed for self_observed, unconfirmed/agent-authored,
        # and retrying (event_id, class_key) returns the same correction and one row.
        host_receipt = await main.enqueue_host_event(
            "watch_hit", {"watcher": "alerts", "event": {"id": 1}}, "watch:1"
        )
        await running(main, host_receipt.id)
        host_first = await call_record(
            service,
            source="self_observed",
            area="workflow",
            class_key="host.retry-check",
        )
        assert host_first["id"] == "COR-001"
        assert host_first["source"] == "self_observed"
        assert host_first["confirmed"] is False
        assert host_first["actor"] == "agent"
        assert host_first["channel"] == "host"
        assert host_first["event_id"] == host_receipt.id
        host_retry = await call_record(
            service,
            source="self_observed",
            area="workflow",
            class_key="host.retry-check",
            summary="Retried wording for same active host event.",
        )
        assert host_retry == host_first
        assert len(rows("SELECT * FROM improvement_corrections")) == 1
        await project(main, host_receipt.id, (("r1", "done"),), ())

        # Active web event: allowed for self_observed and unconfirmed/agent-authored.
        web_receipt = await main.enqueue(web_event("w-self"))
        await running(main, web_receipt.id)
        web_first = await call_record(
            service,
            source="self_observed",
            area="code",
            class_key="web.self-check",
        )
        assert web_first["id"] == "COR-002"
        assert web_first["source"] == "self_observed"
        assert web_first["confirmed"] is False
        assert web_first["actor"] == "agent"
        assert web_first["channel"] == "web"
        assert web_first["event_id"] == web_receipt.id
        assert (
            await call_record(
                service,
                source="self_observed",
                area="code",
                class_key="web.self-check",
            )
            == web_first
        )
        assert len(rows("SELECT * FROM improvement_corrections")) == 2
        web_delivery = rows(
            "SELECT delivery_id FROM main_thread_events WHERE id=?",
            (web_receipt.id,),
        )[0]["delivery_id"]
        web_turn = ReplayTurn(
            f"t-{web_receipt.id}",
            "completed",
            web_delivery,
            (("r2", "done"),),
            steps=(),
        )
        await main.project("root", f"t-{host_receipt.id}", [web_turn], web_turn.id)

        # Active iMessage event: allowed for self_observed and unconfirmed/agent-authored.
        text_id = await inbound_text(adapter, linq, clock, 1, "check status")
        await running(main, text_id)
        imsg_first = await call_record(
            service,
            source="self_observed",
            area="code",
            class_key="imessage.self-check",
        )
        assert imsg_first["id"] == "COR-003"
        assert imsg_first["source"] == "self_observed"
        assert imsg_first["confirmed"] is False
        assert imsg_first["actor"] == "agent"
        assert imsg_first["channel"] == "imessage"
        assert imsg_first["event_id"] == text_id
        assert (
            await call_record(
                service,
                source="self_observed",
                area="code",
                class_key="imessage.self-check",
            )
            == imsg_first
        )
        assert len(rows("SELECT * FROM improvement_corrections")) == 3

    asyncio.run(within(check()))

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
    active = ActiveEvent(
        event_id="evt-mcp-1",
        channel="web",
        sent_at=datetime.now(UTC).isoformat(),
        actor="operator",
        state="running",
    )
    current = {"active": active}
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
        current["active"] = ActiveEvent(
            event_id="evt-host-1",
            channel="host",
            sent_at=datetime.now(UTC).isoformat(),
            actor="host",
            state="running",
        )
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

    def make(key, created_at):
        ev = ActiveEvent(
            event_id=f"ev-{key}",
            channel="web",
            sent_at=created_at.isoformat(),
            actor="operator",
            state="running",
        )
        return improvements.record(
            observation(class_key=key, summary=f"PRIVATE-SUMMARY-{key}"),
            ev,
            at=created_at,
        )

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
