"""NM-265 S1-S3: correction ledger, read API, inert proposal batches, weekly and
on-demand review triggers, activity/watcher trace, concurrency, and retention."""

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
from nm_svc_agent import (
    automations,
    improvement_tools,
    improvements,
    message_tool,
    redaction,
    watch_runner,
    watchers,
)
from nm_svc_agent.improvement_tools import ACTIONS, PROPOSE, RECORD
from nm_svc_agent.improvements import ActiveEvent, ImprovementError
from nm_svc_agent.main_thread import MainThread, ReplayTurn, ThreadInvariant
from nm_svc_agent.registry import RegistryError
from nm_svc_agent.steps import Call
from nm_svc_agent.tools import MCP_PATH, NM_DESCRIBE, NM_WRITE, Tools
from test_native_agent_imessage import Clock, setup, within
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows, stub_admission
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


def _seed_proposal(
    db,
    *,
    public_id: str,
    revision: int = 1,
    state: str = "pending",
    target_kind: str = "skill",
    target_name: str = "code-review",
    title: str = "Proposal title",
    rationale: str = "Proposal rationale",
    expected_benefit: str = "Better outcomes",
    before_document: str | None = "before-v1",
    after_document: str | None = "after-v1",
    diff: str | None = None,
    base_revision: str | None = "rev-1",
    content_hash: str = "hash-1",
    risk: str = "low",
    risk_notes: str = "",
    checks: list[str] | str | None = None,
    privacy_check: str = "passed",
    rollback_plan: str = "Restore previous revision.",
    approval_command: str | None = None,
    created_at: str = "2026-12-21T12:00:00.000000+00:00",
    updated_at: str | None = None,
    terminal_at: str | None = None,
) -> int:
    updated_at = updated_at or created_at
    if terminal_at is None and state in improvements.TERMINAL_PROPOSAL_STATES:
        terminal_at = updated_at
    checks_json = checks if isinstance(checks, str) else json.dumps(checks or [])
    cur = db.execute(
        """INSERT INTO improvement_proposals (
            public_id, current_revision, state, created_at, updated_at, terminal_at
        ) VALUES (?, ?, ?, ?, ?, ?)""",
        (public_id, revision, state, created_at, updated_at, terminal_at),
    )
    pid = cur.lastrowid
    db.execute(
        """INSERT INTO improvement_proposal_revisions (
            proposal_id, revision, target_kind, target_name, title,
            rationale, expected_benefit, before_document, after_document,
            diff, base_revision, content_hash, risk, risk_notes,
            checks_json, privacy_check, rollback_plan, approval_command,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            pid,
            revision,
            target_kind,
            target_name,
            title,
            rationale,
            expected_benefit,
            before_document,
            after_document,
            diff,
            base_revision,
            content_hash,
            risk,
            risk_notes,
            checks_json,
            privacy_check,
            rollback_plan,
            approval_command,
            created_at,
        ),
    )
    return pid


def _revise_proposal(
    db,
    pid: int,
    *,
    revision: int,
    target_kind: str,
    target_name: str,
    title: str,
    rationale: str,
    before_document: str | None,
    after_document: str | None,
    risk: str,
    content_hash: str,
    approval_command: str | None,
    updated_at: str,
    expected_benefit: str = "",
    diff: str | None = None,
    base_revision: str | None = "rev-2",
    risk_notes: str = "",
    checks: list[str] | str | None = None,
    privacy_check: str = "passed",
    rollback_plan: str = "Rollback",
) -> None:
    checks_json = checks if isinstance(checks, str) else json.dumps(checks or [])
    db.execute(
        """INSERT INTO improvement_proposal_revisions (
            proposal_id, revision, target_kind, target_name, title,
            rationale, expected_benefit, before_document, after_document,
            diff, base_revision, content_hash, risk, risk_notes,
            checks_json, privacy_check, rollback_plan, approval_command,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            pid,
            revision,
            target_kind,
            target_name,
            title,
            rationale,
            expected_benefit,
            before_document,
            after_document,
            diff,
            base_revision,
            content_hash,
            risk,
            risk_notes,
            checks_json,
            privacy_check,
            rollback_plan,
            approval_command,
            updated_at,
        ),
    )
    db.execute(
        "UPDATE improvement_proposals SET current_revision=?, updated_at=? WHERE id=?",
        (revision, updated_at, pid),
    )


def test_read_api_filters_bounds_and_inert_approval_command(caplog):
    from nm_svc_agent.main_api import router
    from nm_svc_agent.registry import PROFILES, Registry, _project_improvement

    caplog.set_level(logging.DEBUG)
    now = "2026-12-21T12:00:00.000000+00:00"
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

    # Two valid <= 16 KiB UTF-8 documents whose unified diff exceeds 16 KiB.
    before_doc = "\n".join(f"before-{i:04d}-utf8-é" for i in range(600))
    after_doc = "\n".join(f"after--{i:04d}-utf8-é" for i in range(600))
    assert len(before_doc.encode("utf-8")) <= improvements.MAX_DOCUMENT_BYTES
    assert len(after_doc.encode("utf-8")) <= improvements.MAX_DOCUMENT_BYTES

    with closing(connect("agent")) as db, db:
        p1 = _seed_proposal(
            db,
            public_id="IMP-001",
            revision=2,
            state="pending",
            target_kind="skill",
            target_name="code-review",
            title="Check reviewed head before merge",
            rationale="Repeated merge requests used branch names.",
            expected_benefit="Prevent stale head merges.",
            before_document=before_doc,
            after_document=after_doc,
            diff=None,
            base_revision="rev-1",
            content_hash="hash-1",
            risk="medium",
            risk_notes="Touches review skill only.",
            checks=["uv run pytest tests/test_native_agent_improvements.py"],
            privacy_check="passed",
            rollback_plan="Restore rev-1 via rollback.",
            approval_command="approve IMP-001 r2",
            created_at=now,
        )
        p2 = _seed_proposal(
            db,
            public_id="IMP-002",
            revision=1,
            state="applied",
            target_kind="code",
            target_name="services/agent",
            title="Reject secret approval command pass-through",
            rationale="Ensure inert commands never synthesize or leak secrets.",
            expected_benefit="Safe review rendering.",
            before_document=None,
            after_document="Code brief body",
            diff=None,
            base_revision=None,
            content_hash="hash-2",
            risk="low",
            risk_notes="",
            checks="not-json",
            privacy_check="passed",
            rollback_plan="Revert PR.",
            approval_command="approve sk-1234567890abcdef1234",
            created_at=now,
            terminal_at=now,
        )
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

        skill_only = client.get("/agent/api/improvements?target_kind=skill").json()
        assert [row["id"] for row in skill_only["proposals"]] == ["IMP-001"]
        assert skill_only["counts"]["all"] == 1

        # Proposal detail: bounded streaming diff, evidence, batch, PR, transitions
        detail = client.get("/agent/api/improvements/proposals/IMP-001").json()
        assert detail["id"] == "IMP-001"
        assert detail["approval_command"] == "approve IMP-001 r2"
        assert detail["before_truncated"] is False
        assert detail["after_truncated"] is False
        assert detail["diff_truncated"] is True
        assert len(detail["diff"].encode("utf-8")) <= improvements.MAX_DIFF_BYTES
        assert "-before-0000-utf8-é" in detail["diff"]
        assert [e["id"] for e in detail["evidence"]] == [c2.public_id, c1.public_id]
        assert detail["evidence_truncated"] is False
        assert detail["batch"]["id"] == "BAT-001"
        assert detail["pr"]["number"] == 123
        assert detail["pr"]["review_verdict"] == "pass"
        assert len(detail["transitions"]) == 1
        assert detail["transitions_truncated"] is False
        assert detail["transitions_next_before"] is None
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

        # Improvement projection keeps bounded documents/fields and drops unknown/private ones
        manifests = {m.name: m for m in discover(REPO_ROOT)}
        Registry(manifests)
        projected = _project_improvement(
            detail | {"raw_transcript": "leaked", "author": "private"},
            fields=PROFILES["agent"],
        )
        assert "raw_transcript" not in projected and "author" not in projected
        assert projected["id"] == "IMP-001" and projected["pr"]["number"] == 123
        assert projected["before_document"] == before_doc
        assert projected["diff"] == detail["diff"]
        assert projected["diff_truncated"] is True

    assert "RAW-TRANSCRIPT-SENTINEL" not in caplog.text
    assert "sk-1234567890abcdef1234" not in caplog.text


def test_saved_batch_reads_immutable_proposal_revision_snapshot_after_later_revision():
    t1 = "2026-12-21T12:00:00.000000+00:00"
    t2 = "2026-12-21T13:00:00.000000+00:00"
    main, *_ = asyncio.run(within(setup()))

    async def seed_corr(key: str):
        ev = await main.enqueue(web_event(key))
        await running(main, ev.id)
        stored = improvements.record(observation(class_key=key), await main.active())
        await main.transition(ev.id, "completed", "completed")
        return stored

    c1 = asyncio.run(within(seed_corr("rev-one-ev")))
    c2 = asyncio.run(within(seed_corr("rev-two-ev")))

    with closing(connect("agent")) as db, db:
        pid = _seed_proposal(
            db,
            public_id="IMP-010",
            revision=1,
            target_kind="skill",
            target_name="skill-v1",
            title="Original r1 title",
            rationale="Original r1 rationale",
            before_document="before-doc-v1",
            after_document="after-doc-v1",
            risk="low",
            content_hash="hash-v1",
            approval_command="approve IMP-010 r1",
            created_at=t1,
        )
        db.execute(
            """INSERT INTO improvement_proposal_evidence (
                proposal_id, proposal_revision, correction_id
            ) VALUES (?, 1, ?)""",
            (pid, c1.id),
        )
        bid = db.execute(
            """INSERT INTO improvement_batches (
                public_id, slot, trigger_kind, delivery_state, summary, created_at
            ) VALUES ('BAT-010', '2026-W51', 'scheduled', 'sent', 'Weekly batch', ?)""",
            (t1,),
        ).lastrowid
        db.execute(
            """INSERT INTO improvement_batch_items (
                batch_id, position, proposal_id, proposal_revision
            ) VALUES (?, 1, ?, 1)""",
            (bid, pid),
        )
        _revise_proposal(
            db,
            pid,
            revision=2,
            target_kind="role",
            target_name="role-v2",
            title="Revised r2 title",
            rationale="Revised r2 rationale",
            before_document="before-doc-v2",
            after_document="after-doc-v2",
            risk="high",
            content_hash="hash-v2",
            approval_command="approve IMP-010 r2",
            updated_at=t2,
        )
        db.execute(
            """INSERT INTO improvement_proposal_evidence (
                proposal_id, proposal_revision, correction_id
            ) VALUES (?, 2, ?)""",
            (pid, c2.id),
        )

    # Proposal detail and list intentionally read the current revision (r2) and its evidence.
    detail = improvements.get_proposal("IMP-010")
    assert detail is not None
    assert detail["revision"] == 2
    assert detail["title"] == "Revised r2 title"
    assert detail["before_document"] == "before-doc-v2"
    assert [e["id"] for e in detail["evidence"]] == [c2.public_id]

    listed = improvements.list_proposals()
    assert listed["proposals"][0]["revision"] == 2
    assert listed["proposals"][0]["title"] == "Revised r2 title"
    assert listed["proposals"][0]["target_kind"] == "role"

    # Saved batch reads the exact immutable r1 snapshot, never r2's fields.
    batch = improvements.get_batch("BAT-010")
    assert batch is not None
    item = batch["items"][0]
    assert item["proposal_revision"] == 1
    assert item["title"] == "Original r1 title"
    assert item["target_kind"] == "skill"
    assert item["target_name"] == "skill-v1"
    assert item["risk"] == "low"
    assert item["approval_command"] == "approve IMP-010 r1"

    # Exact rollback documents and revision-bound evidence for r1 survive later revisions.
    r1 = improvements.get_proposal("IMP-010", revision=1)
    assert r1 is not None
    assert r1["revision"] == 1
    assert r1["before_document"] == "before-doc-v1"
    assert r1["after_document"] == "after-doc-v1"
    assert r1["content_hash"] == "hash-v1"
    assert [e["id"] for e in r1["evidence"]] == [c1.public_id]

    # DB triggers and constraints enforce immutability and referential integrity.
    with closing(connect("agent")) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "UPDATE improvement_proposal_revisions SET title='tampered' WHERE proposal_id=? AND revision=1",
                (pid,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "UPDATE improvement_proposals SET current_revision=99 WHERE id=?",
                (pid,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "UPDATE improvement_proposals SET state='applied', terminal_at=NULL WHERE id=?",
                (pid,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO improvement_proposal_evidence (
                    proposal_id, proposal_revision, correction_id
                ) VALUES (?, 99, ?)""",
                (pid, c1.id),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO improvement_batch_items (
                    batch_id, position, proposal_id, proposal_revision
                ) VALUES (?, 2, ?, 99)""",
                (bid, pid),
            )


def test_retention_keeps_correction_and_evidence_for_365_days_after_late_proposal_terminal():
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    old_created = now - timedelta(days=500)
    corr_old_terminal = now - timedelta(days=400)
    corr_recent_terminal = now - timedelta(days=100)
    prop_terminal_recent = now - timedelta(days=100)
    prop_terminal_boundary = now - improvements.CORRECTION_RETENTION
    prop_terminal_expired = now - timedelta(days=366)
    prop_terminal_very_old = now - timedelta(days=500)

    main, *_ = asyncio.run(within(setup()))

    async def seed_corr(key: str):
        ev = await main.enqueue(replace(web_event(key), sent_at=old_created))
        await running(main, ev.id)
        stored = improvements.record(
            observation(class_key=key), await main.active(), at=old_created
        )
        await main.transition(ev.id, "completed", "completed")
        return stored

    c_active_prop = asyncio.run(within(seed_corr("ret-active-prop")))
    c_late_prop = asyncio.run(within(seed_corr("ret-late-prop")))
    c_boundary_prop = asyncio.run(within(seed_corr("ret-boundary-prop")))
    c_multi_prop = asyncio.run(within(seed_corr("ret-multi-prop")))
    c_late_corr = asyncio.run(within(seed_corr("ret-late-corr")))
    c_fully_expired = asyncio.run(within(seed_corr("ret-fully-expired")))

    for c in (
        c_active_prop,
        c_late_prop,
        c_boundary_prop,
        c_multi_prop,
        c_fully_expired,
    ):
        improvements.transition_correction(
            c.public_id, "resolved", at=corr_old_terminal
        )
    improvements.transition_correction(
        c_late_corr.public_id, "resolved", at=corr_recent_terminal
    )

    iso = lambda dt: dt.isoformat(timespec="microseconds")
    with closing(connect("agent")) as db, db:
        p_active = _seed_proposal(
            db,
            public_id="IMP-011",
            state="pending",
            created_at=iso(old_created),
        )
        p_recent = _seed_proposal(
            db,
            public_id="IMP-012",
            state="applied",
            created_at=iso(old_created),
            terminal_at=iso(prop_terminal_recent),
        )
        p_boundary = _seed_proposal(
            db,
            public_id="IMP-013",
            state="rolled_back",
            created_at=iso(old_created),
            terminal_at=iso(prop_terminal_boundary),
        )
        p_old = _seed_proposal(
            db,
            public_id="IMP-014",
            state="failed",
            created_at=iso(old_created),
            terminal_at=iso(prop_terminal_very_old),
        )
        p_expired = _seed_proposal(
            db,
            public_id="IMP-015",
            state="dismissed",
            created_at=iso(old_created),
            terminal_at=iso(prop_terminal_expired),
        )
        for pid, cid in (
            (p_active, c_active_prop.id),
            (p_recent, c_late_prop.id),
            (p_boundary, c_boundary_prop.id),
            # Multi-linked correction: one very old terminal proposal + one recent terminal proposal
            (p_old, c_multi_prop.id),
            (p_recent, c_multi_prop.id),
            # Recent correction linked to an old terminal proposal (later of the two is correction)
            (p_old, c_late_corr.id),
            # Both correction and linked proposal terminal > 365 days ago -> eligible for prune
            (p_expired, c_fully_expired.id),
        ):
            db.execute(
                """INSERT INTO improvement_proposal_evidence (
                    proposal_id, proposal_revision, correction_id
                ) VALUES (?, 1, ?)""",
                (pid, cid),
            )
        # Old batch (> 365d) should prune without deleting proposals or revisions.
        bid = db.execute(
            """INSERT INTO improvement_batches (
                public_id, slot, trigger_kind, delivery_state, summary, created_at
            ) VALUES ('BAT-OLD', '2025-W40', 'scheduled', 'sent', 'Old batch', ?)""",
            (iso(now - timedelta(days=366)),),
        ).lastrowid
        db.execute(
            """INSERT INTO improvement_batch_items (
                batch_id, position, proposal_id, proposal_revision
            ) VALUES (?, 1, ?, 1)""",
            (bid, p_recent),
        )

    pruned = improvements.prune(at=now)
    assert pruned == 1

    for kept in (
        c_active_prop,
        c_late_prop,
        c_boundary_prop,
        c_multi_prop,
        c_late_corr,
    ):
        assert improvements.get_correction(kept.public_id) is not None, kept.class_key
    assert improvements.get_correction(c_fully_expired.public_id) is None

    # Still-retained evidence was NOT cascaded away early.
    detail_recent = improvements.get_proposal("IMP-012")
    assert detail_recent is not None
    assert {e["id"] for e in detail_recent["evidence"]} == {
        c_late_prop.public_id,
        c_multi_prop.public_id,
    }
    detail_boundary = improvements.get_proposal("IMP-013")
    assert detail_boundary is not None
    assert [e["id"] for e in detail_boundary["evidence"]] == [c_boundary_prop.public_id]
    # Old batch was pruned, while its proposal & revision stayed intact.
    assert improvements.get_batch("BAT-OLD") is None


def test_proposal_detail_returns_newest_50_transitions_chronologically_with_latest_facts():
    from nm_svc_agent.main_api import router

    now = "2026-12-21T12:00:00.000000+00:00"
    asyncio.run(within(setup()))

    with closing(connect("agent")) as db, db:
        pid = _seed_proposal(db, public_id="IMP-020", revision=1, created_at=now)
        # Transition 1 carries old failed PR facts; transitions 2..54 are intermediate;
        # transition 55 carries the newest green PR and memory facts.
        for i in range(1, 56):
            if i == 1:
                pr_num, sha, verdict, ci = 77, "oldsha000001", "fail", "failing"
                mem_id, mem_rev = None, None
            elif i == 55:
                pr_num, sha, verdict, ci = 77, "newsha000055", "pass", "green"
                mem_id, mem_rev = "mem-55", "rev-55"
            else:
                pr_num = sha = verdict = ci = mem_id = mem_rev = None
            db.execute(
                """INSERT INTO improvement_transitions (
                    proposal_id, proposal_revision, actor, from_state, to_state,
                    memory_id, memory_revision, pr_number, pr_head_sha,
                    review_verdict, ci_state, result, detail, created_at
                ) VALUES (?, 1, 'agent', 'pending', 'review_ready', ?, ?, ?, ?, ?, ?, 'done', ?, ?)""",
                (pid, mem_id, mem_rev, pr_num, sha, verdict, ci, f"step-{i}", now),
            )
        # Also verify evidence_truncated when > 50 corrections are linked.
        for i in range(1, 53):
            cid = db.execute(
                """INSERT INTO improvement_corrections (
                    public_id, source, event_id, channel, event_at, actor,
                    area, severity, class_key, summary, expected,
                    confirmed, state, created_at, terminal_at
                ) VALUES (?, 'self_observed', ?, 'host', ?, 'agent', 'code', 'low', ?, 's', 'e', 0, 'linked', ?, NULL)""",
                (f"COR-{i:03d}", f"ev-{i}", now, f"k-{i}", now),
            ).lastrowid
            db.execute(
                """INSERT INTO improvement_proposal_evidence (
                    proposal_id, proposal_revision, correction_id
                ) VALUES (?, 1, ?)""",
                (pid, cid),
            )

    detail = improvements.get_proposal("IMP-020")
    assert detail is not None
    assert len(detail["transitions"]) == 50
    assert [t["detail"] for t in detail["transitions"]] == [
        f"step-{i}" for i in range(6, 56)
    ]
    assert detail["pr"] is not None
    assert detail["pr"]["head_sha"] == "newsha000055"
    assert detail["pr"]["review_verdict"] == "pass"
    assert detail["pr"]["ci_state"] == "green"
    assert detail["memory"] == {"entry_id": "mem-55", "revision": "rev-55"}
    assert detail["transitions_truncated"] is True
    assert detail["transitions_next_before"] == detail["transitions"][0]["id"]
    assert len(detail["evidence"]) == 50
    assert detail["evidence_truncated"] is True

    # Honest continuation cursor reads older transitions chronologically while keeping newest PR/memory facts.
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        older = client.get(
            f"/agent/api/improvements/proposals/IMP-020?transitions_before={detail['transitions_next_before']}"
        ).json()
    assert [t["detail"] for t in older["transitions"]] == [
        f"step-{i}" for i in range(1, 6)
    ]
    assert older["transitions_truncated"] is False
    assert older["transitions_next_before"] is None
    assert older["pr"]["head_sha"] == "newsha000055"
    assert older["memory"] == {"entry_id": "mem-55", "revision": "rev-55"}


def test_oversized_stored_documents_refused_before_diff_computation(monkeypatch):
    import difflib

    from nm_svc_agent.main_api import router

    now = "2026-12-21T12:00:00.000000+00:00"
    # Multi-byte UTF-8: 9,000 chars < 16,384 chars, but 18,000 UTF-8 bytes > 16 KiB.
    multibyte_over = "é" * 9000
    assert len(multibyte_over) < improvements.MAX_DOCUMENT_BYTES
    assert len(multibyte_over.encode("utf-8")) > improvements.MAX_DOCUMENT_BYTES

    # 1. Write validation refuses > 16 KiB UTF-8 and secret-like content.
    for kwargs in (
        {"before_document": multibyte_over},
        {"after_document": multibyte_over},
        {"diff": multibyte_over},
    ):
        with pytest.raises(ImprovementError) as exc:
            improvements.validate_revision_documents(**kwargs)
        assert exc.value.code == "field_too_large"
    with pytest.raises(ImprovementError) as exc:
        improvements.validate_revision_documents(
            after_document="token=sk-1234567890abcdef1234"
        )
    assert exc.value.code == "secret_detected"

    # 2. Schema CHECK enforces UTF-8 byte limits directly at SQLite layer.
    with closing(connect("agent")) as db:
        for bad_field in ("before_document", "after_document", "diff"):
            with pytest.raises(sqlite3.IntegrityError), db:
                _seed_proposal(
                    db,
                    public_id=f"IMP-BAD-{bad_field[:3]}",
                    created_at=now,
                    **{bad_field: multibyte_over},
                )

    # 3. Defensive read refusal on legacy/fixture oversize BEFORE splitlines / unified_diff.
    oversized_before = "a" * (improvements.MAX_DOCUMENT_BYTES + 100)
    oversized_after = "b" * (improvements.MAX_DOCUMENT_BYTES + 100)
    with closing(connect("agent")) as db, db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        _seed_proposal(
            db,
            public_id="IMP-030",
            revision=1,
            before_document=oversized_before,
            after_document=oversized_after,
            diff=None,
            created_at=now,
        )
        _seed_proposal(
            db,
            public_id="IMP-031",
            revision=1,
            before_document="ok",
            after_document="ok2",
            diff="d" * (improvements.MAX_DIFF_BYTES + 10),
            created_at=now,
        )

    diff_called = False

    def fail_if_called(*args, **kwargs):
        nonlocal diff_called
        diff_called = True
        return iter(())

    monkeypatch.setattr(difflib, "unified_diff", fail_if_called)

    for pid_str in ("IMP-030", "IMP-031"):
        with pytest.raises(ImprovementError) as raised:
            improvements.get_proposal(pid_str)
        assert raised.value.code == "field_too_large"
    assert diff_called is False

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        resp = client.get("/agent/api/improvements/proposals/IMP-030")
        assert resp.status_code == 422
        assert resp.json()["code"] == "field_too_large"
    assert diff_called is False


def test_computed_diff_streams_without_materializing_unbounded_output(monkeypatch):
    import difflib

    now = "2026-12-21T12:00:00.000000+00:00"
    before_doc = "\n".join(f"before-{i:04d}-é" for i in range(900))
    after_doc = "\n".join(f"after--{i:04d}-é" for i in range(900))
    assert len(before_doc.encode("utf-8")) <= improvements.MAX_DOCUMENT_BYTES
    assert len(after_doc.encode("utf-8")) <= improvements.MAX_DOCUMENT_BYTES

    with closing(connect("agent")) as db, db:
        _seed_proposal(
            db,
            public_id="IMP-032",
            revision=1,
            before_document=before_doc,
            after_document=after_doc,
            diff=None,
            created_at=now,
        )

    real_unified_diff = difflib.unified_diff
    total_available = sum(
        1
        for _ in real_unified_diff(
            before_doc.splitlines(), after_doc.splitlines(), lineterm=""
        )
    )
    yielded = 0

    def counting_diff(*args, **kwargs):
        nonlocal yielded
        for line in real_unified_diff(*args, **kwargs):
            yielded += 1
            yield line

    monkeypatch.setattr(difflib, "unified_diff", counting_diff)

    detail = improvements.get_proposal("IMP-032")
    assert detail is not None
    assert detail["diff_truncated"] is True
    assert len(detail["diff"].encode("utf-8")) <= improvements.MAX_DIFF_BYTES
    assert yielded < total_available


# ---- NM-265 S3: inert proposal batches, review triggers, and activity/watcher trace ----


def draft(correction_ids, **overrides):
    return {
        "target_kind": "skill",
        "target_name": "code-review",
        "title": "Check reviewed head before merge",
        "rationale": "Repeated merge prompts referenced branch names.",
        "expected_benefit": "Prevent stale merges.",
        "correction_ids": list(correction_ids),
        "before_document": "# old skill\n",
        "after_document": "# updated skill\nAlways verify exact reviewed head SHA.\n",
        "base_revision": "rev-1",
        "risk": "low",
        "risk_notes": "Review guidance only.",
        "checks": ["uv run pytest tests/test_native_agent_improvements.py"],
        "rollback_plan": "Restore rev-1 via rollback.",
    } | overrides


async def call_propose(service, proposals, **overrides):
    params = {"proposals": proposals} | overrides
    validated = ACTIONS[PROPOSE].prepare(params)
    return await runner_for_writes(service)._mutate(validated, ["h"])


async def _record_corr(
    main,
    key: str,
    *,
    source: str = "operator_correction",
    severity: str = "medium",
    area: str = "skill",
    at: datetime | None = None,
    summary: str | None = None,
    expected: str | None = None,
    raw_text: str | None = None,
):
    sent = at or datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    ev = await main.enqueue(
        replace(
            web_event(f"corr-{key}-{sent.isoformat()}"),
            sent_at=sent,
            text=raw_text or f"RAW-TRANSCRIPT-{key}",
        )
    )
    await running(main, ev.id)
    stored = improvements.record(
        observation(
            source=source,
            area=area,
            severity=severity,
            class_key=key,
            summary=summary or f"Normalized summary for {key}.",
            expected=expected or f"Normalized expected behavior for {key}.",
        ),
        await main.active(),
        at=sent,
    )
    await main.transition(ev.id, "completed", "completed")
    return stored


def test_batch_selection_priority_caps_dedupe_active_exclusion_and_overflow():
    from nm_svc_agent.main_api import router

    async def check():
        main, service, *_ = await setup()
        t = datetime(2026, 12, 10, tzinfo=UTC)
        records = {}
        for i, (key, kind, severity, source) in enumerate(
            [
                ("active", "code", "critical", "operator_correction"),
                ("critical", "memory", "critical", "operator_correction"),
                ("oldest-high", "skill", "high", "operator_correction"),
                ("next-high", "code", "high", "operator_correction"),
                ("repeat", "skill", "high", "operator_correction"),
                ("skill-overflow", "skill", "medium", "operator_correction"),
                ("prompt", "prompt", "low", "operator_correction"),
                ("cap-overflow", "role", "low", "operator_correction"),
                ("self-critical", "memory", "critical", "self_observed"),
            ]
        ):
            records[key] = await _record_corr(
                main,
                key,
                area=kind,
                severity=severity,
                source=source,
                at=t + timedelta(hours=i),
            )
        repeated = await _record_corr(main, "repeat", at=t + timedelta(days=1))
        with closing(connect("agent")) as db, db:
            for key, state in (("active", "pending"), ("oldest-high", "dismissed")):
                pid = _seed_proposal(
                    db, public_id=f"IMP-{900 + records[key].id}", state=state
                )
                db.execute(
                    "INSERT INTO improvement_proposal_evidence VALUES (?, 1, ?)",
                    (pid, records[key].id),
                )
        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            plan = client.get("/agent/api/improvements/review").json()
        order = ["critical", "oldest-high", "next-high", "repeat", "prompt"]
        assert [g["class_key"] for g in plan["groups"]] == order
        assert plan["excluded_active_corrections"] == 1
        assert plan["overflow_count"] == 3

        ev = await main.enqueue(web_event("priority-review"))
        await running(main, ev.id)
        drafts = [
            draft(
                [c["id"] for c in group["corrections"]],
                target_kind=group["target_kind"],
                target_name=group["class_key"],
            )
            | (
                {
                    "target_name": "preferences",
                    "base_revision": "1" * 64,
                    "before_document": None,
                }
                if group["target_kind"] == "memory"
                else {}
            )
            for group in plan["groups"]
        ]
        for invalid in (
            drafts[:-1],
            drafts[:-1]
            + [draft([records["cap-overflow"].public_id], target_kind="role")],
            drafts + [draft([records["skill-overflow"].public_id])],
            [
                d | {"target_kind": "role"} if i == 0 else d
                for i, d in enumerate(drafts)
            ],
            [
                d | {"correction_ids": [records["repeat"].public_id]} if i == 3 else d
                for i, d in enumerate(drafts)
            ],
            [
                d
                | {
                    "correction_ids": d["correction_ids"]
                    + [records["active"].public_id]
                }
                if i == 2
                else d
                for i, d in enumerate(drafts)
            ],
        ):
            assert (await call_propose(service, invalid))[
                "error"
            ] == "invalid_selection"
            assert rows("SELECT * FROM improvement_batches") == []
            assert rows("SELECT * FROM improvement_batch_items") == []
            assert len(rows("SELECT * FROM improvement_proposals")) == 2
        batch = await call_propose(service, list(reversed(drafts)))
        stored = improvements.get_batch(batch["id"])
        assert [item["target_name"] for item in stored["items"]] == [
            "preferences",
            *order[1:],
        ]
        assert [item["position"] for item in stored["items"]] == [1, 2, 3, 4, 5]
        assert batch["combined_duplicates"] == 1
        assert batch["overflow_count"] == 3
        assert batch["actionable_count"] == 4
        assert batch["items"][-1]["state"] == "blocked_engine_feature"
        assert batch["items"][-1]["approval_command"] is None
        for item in batch["items"][:-1]:
            assert item["approval_command"] == f"approve {item['proposal_id']} r1"
        detail = improvements.get_proposal(batch["items"][3]["proposal_id"])
        assert {e["id"] for e in detail["evidence"]} == {
            repeated.public_id,
            records["repeat"].public_id,
        }
        for key in order:
            assert improvements.get_correction(records[key].public_id).state == "linked"
        assert [g["class_key"] for g in improvements.prepare_review()["groups"]] == [
            "skill-overflow",
            "cap-overflow",
            "self-critical",
        ]

    asyncio.run(within(check()))


def test_propose_refuses_unrelated_host_event():
    async def check():
        main, service, *_ = await setup()
        c = await _record_corr(main, "host.refusal")
        host = await main.enqueue_host_event(
            "improvement_review", {"slot": "2026-W52"}, "unrelated"
        )
        await running(main, host.id)
        assert (await call_propose(service, [draft([c.public_id])]))[
            "error"
        ] == "not_review_event"
        assert rows("SELECT * FROM improvement_batches") == []
        assert improvements.get_correction(c.public_id).state == "pending"

    asyncio.run(within(check()))


def test_concurrent_duplicate_triggers_are_idempotent():
    async def check():
        main, service, *_ = await setup()
        c1 = await _record_corr(main, "conc.one", severity="high")
        c2 = await _record_corr(main, "conc.two", severity="medium", area="code")
        ev = await main.enqueue(web_event("concurrent-review"))
        await running(main, ev.id)
        candidates = [draft([c1.public_id]), draft([c2.public_id], target_kind="code")]
        results = await asyncio.gather(
            *(call_propose(service, candidates) for _ in range(6))
        )
        assert sum(r["created"] for r in results) == 1
        assert len({r["id"] for r in results}) == 1
        assert len({tuple(i["proposal_id"] for i in r["items"]) for r in results}) == 1
        assert len(rows("SELECT * FROM improvement_batches")) == 1
        assert len(rows("SELECT * FROM improvement_proposals")) == 2

    asyncio.run(within(check()))


def test_propose_secret_oversize_and_forged_fields_write_nothing_and_audit(
    monkeypatch, caplog
):
    monkeypatch.setattr(redaction, "_private", ["SUPERSECRETENVVALUE99"])
    caplog.set_level(logging.DEBUG)

    async def check():
        main, service, _adapter, _linq, _clock = await setup()
        c1 = await _record_corr(main, "sec.one", severity="high")
        c2 = await _record_corr(main, "sec.two", severity="medium")
        web = await main.enqueue(web_event("w-propose-sec"))
        await running(main, web.id)

        secret_cases = [
            {"title": "Use sk-1234567890abcdef1234 for auth"},
            {"rationale": "Token ghp_12345678901234567890 appeared"},
            {"expected_benefit": "Stop texting +15555550199"},
            {"target_name": "skill-password=hunter22"},
            {"before_document": "key=SUPERSECRETENVVALUE99"},
            {"after_document": "split sk-\u200b1234567890abcdef1234 hidden"},
            {"diff": "-----BEGIN RSA PRIVATE KEY-----\nabcdef"},
            {"base_revision": "sk-1234567890abcdef1234"},
            {"risk_notes": "api_key=mytopsecret123"},
            {"rollback_plan": "call +15555550199"},
            {"checks": ["run with ghp_12345678901234567890"]},
        ]
        for bad in secret_cases:
            # Mixed valid #1 + secret #2 must write NOTHING atomically.
            res = await call_propose(
                service,
                [
                    draft([c1.public_id], target_name="clean-first"),
                    draft([c2.public_id], **bad),
                ],
            )
            assert res["error"] == "secret_detected", bad

        # Secret in batch summary also writes nothing.
        assert (
            await call_propose(
                service,
                [draft([c1.public_id])],
                summary="token=sk-1234567890abcdef1234",
            )
        )["error"] == "secret_detected"
        # Oversize text fields and multi-byte > 16 KiB documents write nothing.
        multibyte_over = "é" * 9000
        assert len(multibyte_over.encode("utf-8")) > improvements.MAX_DOCUMENT_BYTES
        oversize_cases = [
            {"title": "t" * (improvements.MAX_TITLE_CHARS + 1)},
            {"rationale": "r" * (improvements.MAX_RATIONALE_CHARS + 1)},
            {"before_document": multibyte_over},
            {"after_document": multibyte_over},
            {"diff": multibyte_over},
            {"checks": [f"c-{i}" for i in range(improvements.MAX_CHECKS_ITEMS + 1)]},
        ]
        for bad in oversize_cases:
            res = await call_propose(service, [draft([c1.public_id], **bad)])
            assert res["error"] == "field_too_large", bad

        assert (
            await call_propose(
                service,
                [
                    draft([c1.public_id], target_name=f"t-{i}")
                    for i in range(improvements.MAX_BATCH_PROPOSALS + 1)
                ],
            )
        )["error"] == "invalid_selection"

        # Nonexistent correction id in a mixed batch writes nothing.
        assert (
            await call_propose(
                service,
                [
                    draft([c1.public_id]),
                    draft(["COR-999"], target_name="missing-corr"),
                ],
            )
        )["error"] == "invalid_selection"

        # Zero rows written across every proposal/batch table; corrections still pending.
        for table in (
            "improvement_batches",
            "improvement_batch_items",
            "improvement_proposals",
            "improvement_proposal_revisions",
            "improvement_proposal_evidence",
            "improvement_transitions",
        ):
            assert rows(f"SELECT * FROM {table}") == [], table
        assert improvements.get_correction(c1.public_id).state == "pending"
        assert improvements.get_correction(c2.public_id).state == "pending"

        # Create one valid batch, then confirm a secret retry on the SAME slot STILL refuses.
        created = await call_propose(
            service, [draft([c1.public_id]), draft([c2.public_id])]
        )
        assert created["id"] == "BAT-001" and created["created"] is True
        bad_retry = await call_propose(
            service,
            [draft([c1.public_id], title="leaked sk-1234567890abcdef1234")],
        )
        assert bad_retry["error"] == "secret_detected"

        # Audit rows recorded dispatched + result for every call, and leaked zero secrets.
        audit_rows = rows(
            "SELECT type,tool,summary,result FROM audit_events WHERE tool=? ORDER BY rowid",
            (PROPOSE,),
        )
        expected_calls = len(secret_cases) + 1 + len(oversize_cases) + 2 + 2
        assert len(audit_rows) == expected_calls * 2
        audit_blob = json.dumps(audit_rows)
        for leaked in (
            "sk-1234567890abcdef1234",
            "ghp_12345678901234567890",
            "mytopsecret123",
            "+15555550199",
            "SUPERSECRETENVVALUE99",
            "hunter22",
            "PRIVATE KEY",
        ):
            assert leaked not in audit_blob

    asyncio.run(within(check()))

    # Forged host/state/approval fields are rejected at MCP schema boundary before dispatch.
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    dispatched = []

    async def mutate(validated, headers):
        dispatched.append(validated.name)
        return {"ok": True}

    headers = tools.begin_main("c", mutate)[0]["headers"]
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)
    with TestClient(app, headers=headers) as client:
        is_err, desc = mcp_call(client, NM_DESCRIBE, {"name": PROPOSE})
        assert is_err is False and desc["name"] == PROPOSE and desc["kind"] == "write"
        for forged_top in (
            {"activity_event_id": 1},
            {"watch_hit_id": 1},
            {"main_event_id": "forged"},
            {"delivery_state": "sent"},
        ):
            is_err, body = mcp_call(
                client,
                NM_WRITE,
                {"action": PROPOSE, "params": {"proposals": []} | forged_top},
            )
            assert is_err is True and body["error"]["code"] == "invalid_params"
        for forged_item in (
            {"approval_command": "approve IMP-001 r1"},
            {"state": "approved"},
            {"privacy_check": "passed"},
            {"content_hash": "deadbeef"},
            {"revision": 1},
        ):
            is_err, body = mcp_call(
                client,
                NM_WRITE,
                {
                    "action": PROPOSE,
                    "params": {"proposals": [draft(["COR-001"], **forged_item)]},
                },
            )
            assert is_err is True and body["error"]["code"] == "invalid_params"
    assert dispatched == []

    for leaked in (
        "sk-1234567890abcdef1234",
        "ghp_12345678901234567890",
        "mytopsecret123",
        "+15555550199",
        "SUPERSECRETENVVALUE99",
    ):
        assert leaked not in caplog.text


def test_propose_immutable_revisions_evidence_and_content_hash():
    async def prepare():
        main, service, *_ = await setup()
        c1 = await _record_corr(main, "imm.repeat", severity="high")
        c2 = await _record_corr(
            main, "imm.repeat", severity="medium", at=datetime(2026, 12, 16, tzinfo=UTC)
        )
        ev = await main.enqueue(web_event("immutable-review"))
        await running(main, ev.id)
        batch = await call_propose(
            service,
            [
                draft(
                    [c1.public_id, c2.public_id],
                    target_name="review-head",
                    before_document="before-v1",
                    after_document="after-v1",
                )
            ],
        )
        return batch, c1, c2

    batch, c1, c2 = asyncio.run(within(prepare()))
    pid_str = batch["items"][0]["proposal_id"]
    detail = improvements.get_proposal(pid_str, revision=1)
    assert detail is not None
    assert detail["revision"] == 1
    assert detail["state"] == "pending"
    assert detail["approval_command"] == f"approve {pid_str} r1"
    assert len(detail["content_hash"]) == 64
    assert all(ch in "0123456789abcdef" for ch in detail["content_hash"])
    assert {e["id"] for e in detail["evidence"]} == {c1.public_id, c2.public_id}
    assert detail["before_document"] == "before-v1"
    assert detail["after_document"] == "after-v1"

    with closing(connect("agent")) as db:
        for sql in (
            "UPDATE improvement_proposal_revisions SET title='mutated'",
            "UPDATE improvement_proposal_evidence SET proposal_revision=1",
            "UPDATE improvement_transitions SET detail='mutated'",
            "UPDATE improvement_batch_items SET position=2",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)


def test_propose_audit_dispatched_result_and_unknown_on_cancel(monkeypatch):
    dispatched = {"type": "dispatched", "tool": PROPOSE, "result": None}

    async def check():
        main, service, _adapter, _linq, _clock = await setup()
        c1 = await _record_corr(main, "aud.one", severity="high")
        web = await main.enqueue(web_event("w-aud"))
        await running(main, web.id)

        # 1. Cancelled mid-effect -> dispatched + result=unknown, writes nothing.
        def cancelled_prepare(*args, **kwargs):
            assert rows(
                "SELECT type,tool,result FROM audit_events WHERE tool=? ORDER BY rowid",
                (PROPOSE,),
            ) == [dispatched]
            raise asyncio.CancelledError

        with monkeypatch.context() as mp:
            mp.setattr(improvements, "prepare_batch", cancelled_prepare)
            with pytest.raises(asyncio.CancelledError):
                await call_propose(service, [draft([c1.public_id])])
        assert rows(
            "SELECT type,tool,result FROM audit_events WHERE tool=? ORDER BY rowid",
            (PROPOSE,),
        ) == [dispatched, {"type": "result", "tool": PROPOSE, "result": "unknown"}]
        assert improvements.list_batches()["batches"] == []

        # 2. Normal success -> dispatched + result=done, fixed content-free summary.
        ok = await call_propose(
            service,
            [draft([c1.public_id], title="SENTINEL-PROPOSAL-TITLE")],
        )
        assert ok["id"] == "BAT-001" and ok["created"] is True

        # 3. Completed active event -> refused no_active_event, dispatched + result=failed.
        await main.transition(web.id, "completed", "completed")
        refused = await call_propose(service, [draft([c1.public_id])])
        assert refused["error"] == "no_active_event"

        audit_rows = rows(
            "SELECT type,tool,summary,result FROM audit_events WHERE tool=? ORDER BY rowid",
            (PROPOSE,),
        )
        assert [(r["type"], r["result"]) for r in audit_rows] == [
            ("dispatched", None),
            ("result", "unknown"),
            ("dispatched", None),
            ("result", "done"),
            ("dispatched", None),
            ("result", "failed"),
        ]
        assert all("SENTINEL-PROPOSAL-TITLE" not in r["summary"] for r in audit_rows)

    asyncio.run(within(check()))


def test_activity_privacy_projection_and_real_ingest():
    from nm_svc_activity import store as activity_store
    from nm_svc_activity.app import app as activity_app

    async def prepare():
        main, service, *_ = await setup()
        empty = await main.enqueue(web_event("privacy-empty-review"))
        await running(main, empty.id)
        empty_batch = await call_propose(service, [])
        await main.transition(empty.id, "completed", "completed")
        corr = await _record_corr(
            main,
            "priv.one",
            severity="high",
            summary="SENTINEL-PRIVATE-SUMMARY embarrassing mistake",
            expected="SENTINEL-PRIVATE-EXPECTED personal preference",
            raw_text="SENTINEL-RAW-TRANSCRIPT private chat text",
        )
        ev = await main.enqueue(web_event("privacy-review"))
        await running(main, ev.id)
        batch = await call_propose(
            service,
            [
                draft(
                    [corr.public_id],
                    target_name="SENTINEL-TARGET-NAME",
                    title="SENTINEL-PROPOSAL-PROSE-TITLE",
                    rationale="SENTINEL-RATIONALE-PROSE",
                    before_document="SENTINEL-BEFORE-DOC",
                    after_document="SENTINEL-AFTER-DOC",
                )
            ],
            summary="SENTINEL-BATCH-PROSE-SUMMARY",
        )
        return (
            improvements.get_batch(batch["id"]),
            improvements.get_batch(empty_batch["id"]),
            ev.id,
        )

    batch, empty_batch, event_id = asyncio.run(within(prepare()))

    event = improvements.batch_activity_event(batch)
    assert event["source"] == "agent"
    assert event["kind"] == "improvement_batch_ready"
    assert event["external_id"] == "improvement_batch_ready:BAT-002"
    assert event["extra"]["batch_id"] == "BAT-002"
    assert event["extra"]["slot"] == f"on-demand-{event_id}"
    assert event["extra"]["proposal_ids"] == "IMP-001"
    assert event["extra"]["target_kinds"] == "skill"
    assert "target_names" not in event["extra"]
    assert event["extra"]["states"] == "pending"
    assert event["extra"]["activity_event_id"] is None
    assert event["extra"]["watch_hit_id"] is None
    assert event["extra"]["main_event_id"] == event_id

    # Real activity ingest accepts both populated and 0-proposal batches and dedupes retries.
    empty_event = improvements.batch_activity_event(empty_batch)
    assert empty_event["extra"]["proposal_count"] == 0
    assert empty_event["extra"]["delivery_state"] == "silent"

    activity_store.initialize()
    with closing(TestClient(activity_app)) as client:
        first = client.post("/activity/api/events", json=event)
        again = client.post("/activity/api/events", json=event)
        assert first.status_code == again.status_code == 200
        assert first.json()["created"] is True
        assert again.json() == {"id": first.json()["id"], "created": False}
        empty_resp = client.post("/activity/api/events", json=empty_event)
        assert empty_resp.status_code == 200 and empty_resp.json()["created"] is True
        stored = activity_store.get_event(first.json()["id"])

    serialized = json.dumps(stored)
    for sentinel in (
        "SENTINEL-TARGET-NAME",
        "SENTINEL-PRIVATE-SUMMARY",
        "SENTINEL-PRIVATE-EXPECTED",
        "SENTINEL-RAW-TRANSCRIPT",
        "SENTINEL-PROPOSAL-PROSE-TITLE",
        "SENTINEL-RATIONALE-PROSE",
        "SENTINEL-BEFORE-DOC",
        "SENTINEL-AFTER-DOC",
        "SENTINEL-BATCH-PROSE-SUMMARY",
    ):
        assert sentinel not in serialized


class _StoreActivity:
    """In-process adapter exposing the real activity SQLite store to watch_runner."""

    def __init__(self):
        from nm_svc_activity import store as activity_store

        self._store = activity_store
        self._store.initialize()

    def ingest(self, payload: dict) -> int:
        from nm_svc_activity.model import Event, utc_timestamp

        event = Event(
            payload["source"],
            payload["kind"],
            payload["title"],
            payload.get("url"),
            None,
            None,
            utc_timestamp(datetime.fromisoformat(payload["occurred_at"])),
            payload["external_id"],
            payload["extra"],
        )
        event_id, _created = self._store.ingest_event(event)
        return event_id

    async def newest(self) -> int:
        page = self._store.list_events(
            source=None, kinds=set(), q=None, before=None, after=0, limit=200
        )["events"]
        return int(page[-1]["id"]) if page else 0

    async def after(self, cursor: int, limit: int) -> list[dict]:
        return self._store.list_events(
            source=None, kinds=set(), q=None, before=None, after=cursor, limit=limit
        )["events"]


async def _fail_if_judge_called(*_args, **_kwargs):
    raise AssertionError("watcher judge must never run for improvement-review")


def test_watcher_to_batch_trace_stable_dedupe_and_no_recursion(monkeypatch):
    monkeypatch.setenv("NM_TZ", "America/Toronto")

    async def check():
        main, service, _adapter, _linq, _clock = await setup()
        watchers.initialize()
        automations.initialize()
        automations.install_builtins()
        activity = _StoreActivity()
        c1 = await _record_corr(main, "watch.one", severity="high")

        runner = watch_runner.Runner(
            activity,
            watch_runner.host_events(main.enqueue_host_event),
            _fail_if_judge_called,
        )
        # First poll initializes cursor at 0.
        assert await runner.poll() == 0

        # Emit Monday 09:00 local schedule event.
        schedule_event = automations.improvement_review_event(
            datetime.fromisoformat("2026-12-21T09:00:00-05:00")
        )
        activity_id = activity.ingest(schedule_event)
        assert await runner.poll() == 1

        # Built-in watcher recorded one delivered hit with stable external_id.
        review_watcher = next(
            w for w in watchers.list_watchers() if w["name"] == "improvement-review"
        )
        hit_list = watchers.hits(review_watcher["id"])
        assert len(hit_list) == 1
        hit = hit_list[0]
        assert hit["outcome"] == "delivered"
        assert hit["activity_id"] == activity_id
        assert hit["external_id"] == "improvement-review:2026-W52"
        assert hit["main_event_id"] is not None

        # Claim the delivered host event and call improvement.propose with NO slot/trigger_kind.
        delivery = await main.claim_next()
        assert delivery.id == hit["main_event_id"]
        await main.transition(delivery.id, "running")

        # Emit activity directly into our in-process activity store.
        monkeypatch.setattr(automations, "emit_activity_event", activity.ingest)
        batch = await call_propose(service, [draft([c1.public_id])])
        assert batch["created"] is True
        assert batch["slot"] == "2026-W52"
        assert batch["trigger_kind"] == "scheduled"
        assert batch["activity_event_id"] == activity_id
        assert batch["watch_hit_id"] == hit["id"]
        assert batch["main_event_id"] == delivery.id

        # Emitted agent/improvement_batch_ready event does NOT recursively trigger watcher.
        assert await runner.poll() == 1
        assert len(watchers.hits(review_watcher["id"])) == 1

        # Re-emitting same weekly slot dedupes at activity and produces zero new hits.
        assert activity.ingest(schedule_event) == activity_id
        assert await runner.poll() == 0
        assert len(watchers.hits(review_watcher["id"])) == 1

    asyncio.run(within(check()))


@pytest.mark.parametrize("outcome", ["refused_admission", "delivery_failed"])
def test_delivery_failure_makes_one_attempt_and_leaves_evidence_pending(
    monkeypatch, outcome
):
    monkeypatch.setenv("NM_TZ", "America/Toronto")

    async def check():
        main, _service, _adapter, _linq, _clock = await setup()
        watchers.initialize()
        automations.initialize()
        automations.install_builtins()
        activity = _StoreActivity()
        c1 = await _record_corr(main, "fail.one", severity="high")
        c2 = await _record_corr(main, "fail.two", severity="medium")

        attempts = []

        async def reject_enqueue(kind, payload, dedupe_key):
            attempts.append((kind, payload, dedupe_key))
            if outcome == "delivery_failed":
                raise ValueError("test enqueue failure")
            return await main.enqueue_host_event(kind, payload, dedupe_key)

        assert (
            await main.enqueue_host_event("fixture", {}, "consume-host-share")
        ).state == "accepted"
        monkeypatch.setattr("nm_svc_agent.main_thread.HOST_EVENT_LIMIT", 1)
        runner = watch_runner.Runner(
            activity, watch_runner.host_events(reject_enqueue), _fail_if_judge_called
        )
        assert await runner.poll() == 0

        activity.ingest(
            automations.improvement_review_event(
                datetime.fromisoformat("2026-12-21T09:00:00-05:00")
            )
        )
        assert await runner.poll() == 1
        # Second poll makes ZERO retry attempts (one delivery attempt only).
        assert await runner.poll() == 0
        assert len(attempts) == 1

        review_watcher = next(
            w for w in watchers.list_watchers() if w["name"] == "improvement-review"
        )
        [hit] = watchers.hits(review_watcher["id"])
        assert hit["outcome"] == outcome
        assert hit["detail"] == (
            "host_event_limit"
            if outcome == "refused_admission"
            else "test enqueue failure"
        )
        assert hit["main_event_id"] is None

        # Zero batches created; all evidence corrections remain pending for next week.
        assert improvements.list_batches()["batches"] == []
        assert improvements.get_correction(c1.public_id).state == "pending"
        assert improvements.get_correction(c2.public_id).state == "pending"

    asyncio.run(within(check()))


def test_restart_and_retry_preserve_dedupe_and_immutability(monkeypatch):
    monkeypatch.setenv("NM_TZ", "America/Toronto")

    async def check():
        main, _service, _adapter, _linq, _clock = await setup()
        watchers.initialize()
        automations.initialize()
        automations.install_builtins()
        activity = _StoreActivity()
        c1 = await _record_corr(main, "restart.one", severity="high")

        runner = watch_runner.Runner(
            activity,
            watch_runner.host_events(main.enqueue_host_event),
            _fail_if_judge_called,
        )
        assert await runner.poll() == 0
        activity.ingest(
            automations.improvement_review_event(
                datetime.fromisoformat("2026-12-21T09:00:00-05:00")
            )
        )

        # Simulate crash AFTER MainThread.enqueue_host_event succeeded, BEFORE watch_hits commit.
        real_commit = watchers.commit

        def crash_commit(hits, activity_id=None):
            if hits:
                raise RuntimeError("simulated crash before hit commit")
            return real_commit(hits, activity_id)

        monkeypatch.setattr(watchers, "commit", crash_commit)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await runner.poll()

        # Simulate full service restart: reopen MainThread, re-run initializers, poll again.
        monkeypatch.setattr(watchers, "commit", real_commit)
        improvements.initialize()
        watchers.initialize()
        automations.initialize()
        automations.install_builtins()
        reopened = await MainThread.open()
        restarted_runner = watch_runner.Runner(
            activity,
            watch_runner.host_events(reopened.enqueue_host_event),
            _fail_if_judge_called,
        )
        # The queued event may run before the hit recording resumes.
        delivery = await reopened.claim_next()
        await reopened.transition(delivery.id, "running")
        first = improvements.prepare_batch(
            [draft([c1.public_id])], await reopened.active()
        )
        assert first["watch_hit_id"] is None

        assert await restarted_runner.poll() == 1
        host_events = rows("SELECT id FROM main_thread_events WHERE channel='host'")
        assert host_events == [{"id": delivery.id}]
        review_watcher = next(
            w for w in watchers.list_watchers() if w["name"] == "improvement-review"
        )
        [hit] = watchers.hits(review_watcher["id"])
        assert hit["main_event_id"] == delivery.id
        assert improvements.get_batch(first["id"])["watch_hit_id"] == hit["id"]

        improvements.initialize()
        reopened2 = await MainThread.open()
        retry = improvements.prepare_batch(
            [draft([c1.public_id], title="Different retry title")],
            await reopened2.active(),
        )
        assert first["created"] is True and retry["created"] is False
        assert retry["id"] == first["id"]
        assert retry["items"] == first["items"]
        assert (
            improvements.get_proposal(first["items"][0]["proposal_id"])["title"]
            == "Check reviewed head before merge"
        )

    asyncio.run(within(check()))


def test_no_direct_message_or_application_side_effects(monkeypatch):
    from nm_svc_agent.main_api import router

    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    monkeypatch.setenv("NM_TZ", "America/Toronto")

    async def check():
        clock = Clock()
        main, service, adapter, linq, _ = await setup(clock=clock)
        watchers.initialize()
        automations.initialize()
        automations.install_builtins()
        activity = _StoreActivity()
        c1 = await _record_corr(main, "sidefx.one", severity="high")

        # 1. Schedule + watcher delivery sends ZERO texts directly.
        runner = watch_runner.Runner(
            activity,
            watch_runner.host_events(main.enqueue_host_event),
            _fail_if_judge_called,
        )
        await runner.poll()
        activity.ingest(
            automations.improvement_review_event(
                datetime.fromisoformat("2026-12-21T09:00:00-05:00")
            )
        )
        await runner.poll()
        await drain(adapter, clock)
        assert linq.texts() == []
        assert rows("SELECT * FROM main_thread_messages") == []
        assert rows("SELECT * FROM main_thread_outbound") == []

        # 2. improvement.propose with actionable proposal sends ZERO texts and applies NOTHING.
        delivery = await main.claim_next()
        await main.transition(delivery.id, "running")
        monkeypatch.setattr(automations, "emit_activity_event", activity.ingest)
        batch = await call_propose(service, [draft([c1.public_id])])
        await drain(adapter, clock)
        assert linq.texts() == []
        assert rows("SELECT * FROM main_thread_messages") == []
        assert batch["delivery_state"] == "pending"
        assert batch["items"][0]["state"] == "pending"
        assert batch["items"][0]["approval_command"] == "approve IMP-001 r1"

        # 3. Only explicit message() texts the operator, and links delivery_message_id.
        digest = batch["message_text"]
        assert (
            digest
            == "self-improvement review: BAT-001\napprove IMP-001 r1\nfull details are in agent improvements."
        )
        msg_receipt = await runner_for_writes(service)._mutate(
            message_tool.prepare({"text": digest}), ["h"]
        )
        await drain(adapter, clock)
        assert linq.texts() == [digest]
        updated = improvements.get_batch(batch["id"])
        assert updated is not None
        assert updated["delivery_state"] == "sent"
        assert updated["delivery_message_id"] == msg_receipt["id"]
        await main.transition(delivery.id, "completed", "completed")

        # 4. Zero-proposal review records silent batch and sends ZERO phone texts.
        ev_silent = await main.enqueue(web_event("silent-review"))
        await running(main, ev_silent.id)
        silent = await call_propose(service, [])
        await drain(adapter, clock)
        assert silent["delivery_state"] == "silent"
        assert silent["actionable_count"] == 0
        assert silent["items"] == []
        assert linq.texts() == [digest]  # unchanged

    asyncio.run(within(check()))

    # 5. No rollback/dismiss/merge MCP actions or direct HTTP approval/rollback routes exist.
    for forbidden in (
        "improvement.rollback",
        "improvement.dismiss",
        "improvement.merge_result",
    ):
        assert forbidden not in ACTIONS
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.post("/agent/api/improvements/batches", json={}).status_code in (
            404,
            405,
        )
        assert client.post(
            "/agent/api/improvements/proposals/IMP-001/approve", json={}
        ).status_code in (404, 405)
        assert client.post(
            "/agent/api/improvements/proposals/IMP-001/rollback", json={}
        ).status_code in (404, 405)


def test_propose_rejects_omitted_higher_priority_eligible_correction():
    """Requirement A: host-owned selection across the full eligible ledger rejects
    any submission that omits a higher-priority eligible correction, writing nothing."""

    async def check():
        main, service, _adapter, _linq, _clock = await setup()
        t0 = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
        c_crit = await _record_corr(
            main, "reqa.crit", source="operator_correction", severity="critical", at=t0
        )
        c_low = await _record_corr(
            main,
            "reqa.low",
            source="operator_correction",
            severity="low",
            at=t0 + timedelta(hours=1),
        )
        ev = await main.enqueue(web_event("reqa-review"))
        await running(main, ev.id)

        # Model omits eligible confirmed critical correction and submits only confirmed low.
        res = await call_propose(
            service, [draft([c_low.public_id], target_name="only-low-omits-crit")]
        )
        assert res.get("error") == "invalid_selection", res
        for table in (
            "improvement_batches",
            "improvement_batch_items",
            "improvement_proposals",
            "improvement_proposal_revisions",
            "improvement_proposal_evidence",
            "improvement_transitions",
        ):
            assert rows(f"SELECT * FROM {table}") == [], table
        assert improvements.get_correction(c_crit.public_id).state == "pending"
        assert improvements.get_correction(c_low.public_id).state == "pending"

        # Submitting empty proposals when eligible corrections exist is also refused.
        empty_res = await call_propose(service, [])
        assert empty_res.get("error") == "invalid_selection", empty_res
        assert rows("SELECT * FROM improvement_batches") == []

    asyncio.run(within(check()))


def test_propose_schema_forbids_slot_and_trigger_kind_and_enforces_single_batch_per_event():
    """Requirement B: public schema forbids slot and trigger_kind; host derives
    one exact batch per active event and duplicate retry returns the same batch."""
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    dispatched = []

    async def mutate(validated, headers):
        dispatched.append(validated.name)
        return {"ok": True}

    headers = tools.begin_main("c", mutate)[0]["headers"]
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)
    with TestClient(app, headers=headers) as client:
        is_err, desc = mcp_call(client, NM_DESCRIBE, {"name": PROPOSE})
        assert is_err is False
        props = set(desc["params_schema"]["properties"].keys())
        assert "slot" not in props
        assert "trigger_kind" not in props
        assert props == {"summary", "proposals"}
        for forbidden in (
            {"slot": "2026-W52"},
            {"slot": "on-demand-custom"},
            {"trigger_kind": "scheduled"},
            {"trigger_kind": "on_demand"},
            {"trigger_kind": "urgent"},
            {"activity_event_id": 1},
            {"watch_hit_id": 1},
            {"main_event_id": "forged"},
            {"delivery_state": "sent"},
            {"delivery_message_id": "msg-1"},
        ):
            is_err, body = mcp_call(
                client,
                NM_WRITE,
                {"action": PROPOSE, "params": {"proposals": []} | forbidden},
            )
            assert is_err is True and body["error"]["code"] == "invalid_params", (
                forbidden,
                body,
            )
    assert dispatched == []

    async def check():
        main, service, _adapter, _linq, _clock = await setup()
        c1 = await _record_corr(main, "reqb.one", severity="high")
        ev = await main.enqueue(web_event("reqb-review"))
        await running(main, ev.id)

        first = await call_propose(
            service, [draft([c1.public_id], target_name="single-target")]
        )
        assert first["created"] is True
        assert first["slot"] == f"on-demand-{ev.id}"
        assert first["trigger_kind"] == "on_demand"
        assert first["main_event_id"] == ev.id

        # Duplicate retry during same active event returns the exact same batch; zero second batch.
        retry = await call_propose(
            service, [draft([c1.public_id], target_name="single-target")]
        )
        assert retry["created"] is False
        assert retry["id"] == first["id"]
        assert retry["items"] == first["items"]
        assert len(rows("SELECT * FROM improvement_batches")) == 1

        # Database level enforces at most one batch per non-null main_event_id.
        with closing(connect("agent")) as db, pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO improvement_batches (
                    public_id, slot, trigger_kind, main_event_id,
                    delivery_state, summary, created_at
                ) VALUES ('BAT-999', 'other-slot', 'on_demand', ?, 'pending', '', ?)""",
                (ev.id, "2026-12-21T12:00:00.000000+00:00"),
            )

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    "end_mode",
    ["completed_no_message", "message_refused", "turn_error", "restart_interrupted"],
)
def test_review_turn_without_message_finalizes_batch_and_restores_selected_evidence(
    end_mode, monkeypatch
):
    """Requirement C: when a review turn ends without a successful message (completed
    silently, refused message, or error), the production turn-completion seam atomically
    finalizes the exact batch, moves its proposals to a terminal state via append-only
    transitions, and restores selected corrections to pending eligibility."""
    monkeypatch.delenv("NM_AGENT_IMESSAGE_ENABLED", raising=False)

    async def check():
        main, service, _adapter, _linq, _clock = await setup()
        c1 = await _record_corr(main, f"reqc.{end_mode}", severity="high")
        ev = await main.enqueue(web_event(f"reqc-{end_mode}"))
        await running(main, ev.id)

        batch = await call_propose(
            service, [draft([c1.public_id], target_name=f"target-{end_mode}")]
        )
        assert batch["created"] is True
        assert batch["delivery_state"] == "pending"
        proposal_id = batch["items"][0]["proposal_id"]
        assert improvements.get_correction(c1.public_id).state == "linked"

        if end_mode == "message_refused":
            refused = await runner_for_writes(service)._mutate(
                message_tool.prepare({"text": "digest"}), ["h"]
            )
            assert refused == {"error": "imessage_disabled"}
            await project(main, ev.id, [("r1", "could not text")], [])
        elif end_mode == "completed_no_message":
            await project(main, ev.id, [("r1", "done without texting")], [])
        else:
            delivery_id = rows(
                "SELECT delivery_id FROM main_thread_events WHERE id=?", (ev.id,)
            )[0]["delivery_id"]
            terminal = "interrupted" if end_mode == "restart_interrupted" else "error"
            turn = ReplayTurn(f"t-{ev.id}", terminal, delivery_id, [])
            if terminal == "interrupted":
                main = await MainThread.open()
            await main.project("root", None, [turn], turn.id)

        # Exact batch finalized terminal; proposal moved terminal via append-only transition;
        # selected correction restored to pending and eligible for the next review.
        after_batch = improvements.get_batch(batch["id"])
        assert after_batch is not None
        assert after_batch["delivery_state"] == "failed"
        assert after_batch["delivery_message_id"] is None

        after_prop = improvements.get_proposal(proposal_id)
        assert after_prop is not None
        assert after_prop["state"] in improvements.TERMINAL_PROPOSAL_STATES
        assert after_prop["state"] == "failed"
        assert len(after_prop["transitions"]) == 2
        assert after_prop["transitions"][-1]["from_state"] == "pending"
        assert after_prop["transitions"][-1]["to_state"] == "failed"
        assert after_prop["transitions"][-1]["actor"] == "system"
        assert after_prop["transitions"][-1]["result"] == "failed"

        after_corr = improvements.get_correction(c1.public_id)
        assert after_corr is not None
        assert after_corr.state == "pending"
        assert after_corr.terminal_at is None
        review = improvements.prepare_review()
        assert [g["class_key"] for g in review["groups"]] == [f"reqc.{end_mode}"]

        # Restart + duplicate identical terminal notification is idempotent; conflicting replay refused.
        improvements.initialize()
        reopened = await MainThread.open()
        state, reason = {
            "turn_error": ("failed", "error"),
            "restart_interrupted": ("failed", "interrupted"),
        }.get(end_mode, ("completed", "completed"))
        await reopened.transition(ev.id, state, reason)
        assert improvements.get_batch(batch["id"]) == after_batch
        assert len(improvements.get_proposal(proposal_id)["transitions"]) == 2
        with pytest.raises(ThreadInvariant):
            await reopened.transition(ev.id, "cancelled", "disconnect")
        assert improvements.get_batch(batch["id"]) == after_batch

        # Next review turn picks up the restored correction cleanly.
        stub_admission(reopened)
        service.thread = reopened
        ev2 = await reopened.enqueue(web_event(f"reqc-next-{end_mode}"))
        await running(reopened, ev2.id)
        next_batch = await call_propose(
            service, [draft([c1.public_id], target_name=f"target-retry-{end_mode}")]
        )
        assert next_batch["created"] is True
        assert next_batch["id"] != batch["id"]
        assert next_batch["items"][0]["proposal_id"] != proposal_id

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "publish_failure",
        "message_finalize_failure",
        "terminal_finalize_failure",
        "cancel_message",
    ],
)
def test_review_delivery_transaction_matrix(case, monkeypatch, caplog):
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    private = "fixture-private-candidate"
    published = []

    def publish(payload):
        published.append(payload)
        if case == "publish_failure":
            raise RuntimeError(private)

    monkeypatch.setattr(automations, "emit_activity_event", publish)

    async def check():
        main, service, adapter, linq, clock = await setup()
        old_ev = await main.enqueue(web_event("other-batch"))
        await running(main, old_ev.id)
        old = await call_propose(service, [])
        await main.transition(old_ev.id, "completed", "completed")
        old_view = improvements.get_batch(old["id"])
        corr = await _record_corr(main, "matrix.one", summary=private)
        ev = await main.enqueue(web_event("matrix-review"))
        await running(main, ev.id)
        proposals = [
            draft([corr.public_id], target_name=private, after_document=private)
        ]
        batch = await call_propose(service, proposals, summary=private)
        assert batch["created"] and batch["delivery_state"] == "pending"
        assert (await call_propose(service, proposals))["created"] is False
        assert (await call_propose(service, []))["error"] == "invalid_selection"
        runner = runner_for_writes(service)
        digest = batch["message_text"]
        send = message_tool.prepare({"text": digest})
        refused = await runner._mutate(message_tool.prepare({"text": private}), ["h"])
        assert refused == {"error": "review_message_refused"}
        assert rows("SELECT * FROM main_thread_messages") == []
        if case == "cancel_message":
            real_add = main.add_message
            entered = asyncio.Event()

            async def hold_add(*args, **kwargs):
                entered.set()
                await asyncio.wait_for(asyncio.Future(), 3)
                return await real_add(*args, **kwargs)

            with monkeypatch.context() as mp:
                mp.setattr(main, "add_message", hold_add)
                task = asyncio.create_task(runner._mutate(send, ["h"]))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 2)
        elif case in ("message_finalize_failure", "terminal_finalize_failure"):
            with closing(connect("agent")) as db, db:
                db.execute("""CREATE TRIGGER fail_finalize BEFORE UPDATE OF delivery_state ON improvement_batches
                              BEGIN SELECT RAISE(ABORT, 'test finalizer failure'); END""")
            try:
                with pytest.raises(
                    sqlite3.IntegrityError, match="test finalizer failure"
                ):
                    if case == "message_finalize_failure":
                        await runner._mutate(send, ["h"])
                    else:
                        await main.transition(ev.id, "completed", "completed")
                assert (await main.active()).id == ev.id
                assert (
                    improvements.get_batch(batch["id"])["delivery_state"] == "pending"
                )
                assert improvements.get_correction(corr.public_id).state == "linked"
                assert (
                    len(
                        improvements.get_proposal(batch["items"][0]["proposal_id"])[
                            "transitions"
                        ]
                    )
                    == 1
                )
            finally:
                with closing(connect("agent")) as db, db:
                    db.execute("DROP TRIGGER fail_finalize")
        else:
            receipt = await runner._mutate(send, ["h"])
            assert rows("SELECT id,event_id,text FROM main_thread_messages") == [
                {"id": receipt["id"], "event_id": ev.id, "text": digest}
            ]
            assert (
                improvements.get_batch(batch["id"])["delivery_message_id"]
                == receipt["id"]
            )
            assert await runner._mutate(send, ["h"]) == {
                "error": "review_message_refused"
            }

        sent = case in ("success", "publish_failure")
        reopened = await MainThread.open()
        await reopened.transition(ev.id, "completed", "completed")
        result = improvements.get_batch(batch["id"])
        await reopened.transition(ev.id, "completed", "completed")
        assert improvements.get_batch(batch["id"]) == result
        assert result["delivery_state"] == ("sent" if sent else "failed")
        assert improvements.get_correction(corr.public_id).state == (
            "linked" if sent else "pending"
        )
        assert improvements.get_batch(old["id"]) == old_view
        assert len(rows("SELECT * FROM main_thread_messages")) == int(sent)
        await drain(adapter, clock)
        assert linq.texts() == ([digest] if sent else [])
        assert len(published) == 2
        assert private not in json.dumps(
            published + linq.texts() + rows("SELECT summary FROM audit_events")
        )
        assert private not in caplog.text

    asyncio.run(within(check()))


def test_cancel_after_review_host_enqueue_replays_one_event_and_one_hit(monkeypatch):
    async def check():
        main, _, *_ = await setup()
        watchers.initialize()
        automations.initialize()
        automations.install_builtins()
        activity = _StoreActivity()
        enqueued = asyncio.Event()

        async def pause_after_enqueue(kind, payload, key):
            receipt = await main.enqueue_host_event(kind, payload, key)
            assert receipt.state == "accepted"
            enqueued.set()
            await asyncio.wait_for(asyncio.Future(), 3)
            return receipt

        runner = watch_runner.Runner(
            activity,
            watch_runner.host_events(pause_after_enqueue),
            _fail_if_judge_called,
        )
        assert await runner.poll() == 0
        event = automations.improvement_review_event(
            datetime.fromisoformat("2026-12-21T09:00:00+00:00")
        )
        private = "fixture-private-schedule-body"
        event |= {"title": private, "extra": {"text": private}}
        activity_id = activity.ingest(event)
        task = asyncio.create_task(runner.poll())
        try:
            await asyncio.wait_for(enqueued.wait(), 2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        [accepted] = rows(
            "SELECT id,context FROM main_thread_events WHERE channel='host'"
        )
        assert private not in accepted["context"]
        assert rows("SELECT * FROM watch_hits") == []
        assert rows("SELECT * FROM improvement_batches") == []
        reopened = await MainThread.open()
        runner = watch_runner.Runner(
            activity,
            watch_runner.host_events(reopened.enqueue_host_event),
            _fail_if_judge_called,
        )
        assert await runner.poll() == 1
        assert await runner.poll() == 0
        assert rows(
            "SELECT id, context FROM main_thread_events WHERE channel='host'"
        ) == [accepted]
        [hit] = watchers.hits()
        assert (
            hit["main_event_id"] == accepted["id"] and hit["activity_id"] == activity_id
        )
        assert private not in json.dumps(hit)

    monkeypatch.setenv("NM_TZ", "UTC")
    asyncio.run(within(check()))
