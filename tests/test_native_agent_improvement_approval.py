"""NM-265 S4: exact operator approval and memory-backed proposal application.

Covers exact command grammar and near-miss refusals, standalone operator-event
proof (web/iMessage vs host/relay/joined/tapback/forged), append-only state
transitions (pending -> approved -> applying -> applied / needs_revision /
blocked / failed), live zeta Serve Memory CAS checks, duplicate/restart
idempotency vs conflicting replay, await-point cancellation and SQLite atomicity,
activity publish failure isolation, zero private-data leakage, schema migration
from S3 tables, and mutation-sensitive checks for exact-text and CAS invariants.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nm_core.agent import FEATURES, MEMORY_FEATURES
from nm_core.db import DatabaseBusy, connect
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT
from nm_svc_agent import (
    automations,
    improvement_tools,
    improvements,
    message_tool,
    redaction,
    zeta_view,
)
from nm_svc_agent.improvement_tools import ACTIONS
from nm_svc_agent.improvements import ActiveEvent, ImprovementError
from nm_svc_agent.main_api import router
from nm_svc_agent.main_thread import ChannelEvent, MainThread, Presentation
from nm_svc_agent.memory import Memory
from nm_svc_agent.tapback import EVENT_PREFIX as TAPBACK_PREFIX
from nm_svc_agent.tools import MCP_PATH, NM_DESCRIBE, NM_WRITE, Tools
from nm_svc_agent.zeta_client import Client, Rejected
from test_native_agent_imessage import setup, within
from test_native_agent_improvements import (
    _record_corr,
    _seed_proposal,
    call_propose,
    mcp_call,
)
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows, stub_admission
from test_native_agent_media import runner_for_writes, running

PROJECT = "p_" + "1" * 32
ENTRY_1 = "m_" + "a" * 32
ENTRY_2 = "m_" + "b" * 32
VERSION_1 = "c" * 32
VERSION_2 = "d" * 32
REV_1 = "1" * 64
REV_2 = "2" * 64
REV_STALE = "9" * 64


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    improvements.initialize()


class StatefulFakeZeta:
    """In-memory zeta Serve controller speaking the real Memory protocol."""

    check_hello = Client.check_hello

    def __init__(
        self,
        *,
        revision: str = REV_1,
        profile: str = "messaging",
        entries: dict[str, dict[str, Any]] | None = None,
        kinds: tuple[str, ...] = (
            "people",
            "preferences",
            "routines",
            "threads",
            "commitments",
        ),
        features=(*FEATURES, *MEMORY_FEATURES),
    ):
        self.revision = revision
        self.profile = profile
        self.kinds = list(kinds)
        self.entries: dict[str, dict[str, Any]] = dict(entries or {})
        self.features = features
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.updates: list[dict[str, Any]] = []
        self.versions: dict[str, dict[str, Any]] = {}
        self.next_entry_seq = 1
        self.next_rev_seq = 2
        self.closed_count = 0
        self.faults: dict[str, Any] = {}

    def _next_revision(self) -> str:
        rev = f"{self.next_rev_seq:064x}"
        self.next_rev_seq += 1
        return rev

    def _next_entry_id(self) -> str:
        eid = f"m_{self.next_entry_seq:032x}"
        self.next_entry_seq += 1
        return eid

    def _next_version_id(self) -> str:
        return f"{len(self.versions) + 1:032x}"

    def _raise_fault(self, method: str, params: dict[str, Any]):
        fault = self.faults.get(method)
        if fault is None:
            return
        if callable(fault):
            result = fault(self, params)
            if isinstance(result, BaseException):
                raise result
            return result
        if isinstance(fault, list):
            if fault:
                item = fault.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item
            return
        if isinstance(fault, BaseException):
            raise fault
        return fault

    async def call(self, method: str, **params):
        self.calls.append((method, params))
        if method == "hello":
            return {
                "protocol_version": "1.2",
                "instance_id": "fake-zeta",
                "enforce_approvals": False,
                "default_approval_mode": "allow",
                "capabilities": {"features": list(self.features)},
            }
        if method == "list_projects":
            root = str(zeta_view.workspace_path(zeta_view.data_dir()))
            return {"projects": [{"id": PROJECT, "roots": [root]}]}

        if method == "project_memory_update":
            self.updates.append(params)

        injected = self._raise_fault(method, params)
        if injected is not None:
            return injected

        if method == "project_show":
            return {
                "project": {"id": PROJECT},
                "memory": {
                    "digest": self.revision,
                    "profile": self.profile,
                    "kinds": [
                        {"key": k, "name": k.title(), "rendered": f"# {k.title()}\n"}
                        for k in self.kinds
                    ],
                },
            }
        if method == "state_memory":
            items = [
                {
                    "memory_id": eid,
                    "kind": entry["kind"],
                    "automatic": entry.get("automatic", False),
                    "accepted": entry.get("accepted", True),
                    "summary": entry["body"].splitlines()[0][:120],
                    "created_ns": 1_797_000_000_000_000_000,
                    "updated_ns": 1_797_000_000_000_000_000,
                    "source_session_id": "s1",
                }
                for eid, entry in self.entries.items()
            ]
            return {"items": items, "next_cursor": None}
        if method == "state_memory_detail":
            eid = params["memory_id"]
            if eid not in self.entries:
                raise Rejected(
                    {
                        "code": -32602,
                        "message": "missing",
                        "data": {"reason": "missing"},
                    }
                )
            entry = self.entries[eid]
            return {
                "memory": {
                    "memory_id": eid,
                    "kind": entry["kind"],
                    "automatic": entry.get("automatic", False),
                    "accepted": entry.get("accepted", True),
                    "summary": entry["body"].splitlines()[0][:120],
                    "created_ns": 1_797_000_000_000_000_000,
                    "updated_ns": 1_797_000_000_000_000_000,
                    "source_session_id": "s1",
                },
                "body": entry["body"],
                "truncated": entry.get("truncated", False),
            }
        if method == "project_memory_log":
            vid = params.get("version_id")
            if vid is not None:
                return {"version": self.versions[vid]}
            eid = params.get("entry_id")
            matching = [
                v
                for v in self.versions.values()
                if eid is None
                or any(
                    e["id"] == eid for e in (*v["after_entries"], *v["before_entries"])
                )
            ]
            return {"versions": matching}
        if method == "project_memory_update":
            if params["revision"] != self.revision:
                raise Rejected(
                    {
                        "code": -32009,
                        "message": "owner private text",
                        "data": {
                            "code": "stale_project_memory_revision",
                            "reason": "stale_project_memory_revision",
                        },
                    }
                )
            mutation = params["mutation"]
            op = mutation["op"]
            vid = self._next_version_id()
            if op == "add":
                kind = mutation["kind"]
                if kind not in self.kinds:
                    raise Rejected(
                        {
                            "code": -32602,
                            "message": "owner private text",
                            "data": {"reason": "invalid_kind"},
                        }
                    )
                eid = self._next_entry_id()
                self.entries[eid] = {
                    "kind": kind,
                    "body": mutation["content"],
                    "automatic": False,
                    "accepted": True,
                }
                self.versions[vid] = {
                    "version": vid,
                    "created_at": "2026-12-21T12:00:00Z",
                    "kind": kind,
                    "operations": [
                        {
                            "type": "add",
                            "automatic": False,
                            "reason": "",
                            "target_ids": [],
                            "result_ids": [eid],
                        }
                    ],
                    "before_entries": [],
                    "after_entries": [{"id": eid, "sources": []}],
                    "diff": f"+ {mutation['content']}",
                    "diff_truncated": False,
                }
            elif op == "update":
                eid = mutation["target"]
                if eid not in self.entries:
                    raise Rejected(
                        {
                            "code": -32602,
                            "message": "owner private text",
                            "data": {"reason": "operation_rejected"},
                        }
                    )
                old_kind = self.entries[eid]["kind"]
                self.entries[eid] = {
                    "kind": old_kind,
                    "body": mutation["content"],
                    "automatic": False,
                    "accepted": True,
                }
                self.versions[vid] = {
                    "version": vid,
                    "created_at": "2026-12-21T12:00:00Z",
                    "kind": old_kind,
                    "operations": [
                        {
                            "type": "update",
                            "automatic": False,
                            "reason": "",
                            "target_ids": [eid],
                            "result_ids": [eid],
                        }
                    ],
                    "before_entries": [{"id": eid, "sources": []}],
                    "after_entries": [{"id": eid, "sources": []}],
                    "diff": f"+ {mutation['content']}",
                    "diff_truncated": False,
                }
            else:
                raise AssertionError(f"unexpected memory op {op}")
            self.revision = self._next_revision()
            return {
                "revision": self.revision,
                "data": {"format": 2, "version_id": vid},
            }
        raise AssertionError(f"unexpected zeta method {method}")

    async def close(self):
        self.closed_count += 1


def _rejected(number: int, **data):
    return Rejected(
        {"code": number, "message": "owner private error text", "data": data}
    )


def _bind_fake_zeta(monkeypatch, zeta: StatefulFakeZeta):
    async def connect_fake(path):
        return zeta

    monkeypatch.setattr(Client, "connect", connect_fake)


def _seed_memory_proposal(
    *,
    public_id: str = "IMP-001",
    revision: int = 1,
    state: str = "pending",
    target_kind: str = "memory",
    target_name: str = "preferences",
    title: str = "Keep full ticket details expanded",
    rationale: str = "Operator corrected collapsed ticket answers.",
    before_document: str | None = None,
    after_document: str = "Show full ticket body without collapsing sections.",
    diff: str | None = None,
    base_revision: str | None = REV_1,
    content_hash: str | None = None,
    approval_command: str | None = None,
    correction_ids: tuple[int, ...] = (),
) -> int:
    if approval_command is None and state == "pending":
        approval_command = f"approve {public_id} r{revision}"
    if content_hash is None:
        canonical = json.dumps(
            {
                "target_kind": target_kind,
                "target_name": target_name,
                "base_revision": base_revision,
                "before_document": before_document,
                "after_document": after_document,
                "diff": diff,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    now = "2026-12-21T12:00:00.000000+00:00"
    with closing(connect("agent")) as db, db:
        pid = _seed_proposal(
            db,
            public_id=public_id,
            revision=revision,
            state=state,
            target_kind=target_kind,
            target_name=target_name,
            title=title,
            rationale=rationale,
            before_document=before_document,
            after_document=after_document,
            diff=diff,
            base_revision=base_revision,
            content_hash=content_hash,
            approval_command=approval_command,
            created_at=now,
        )
        db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, operator_event_id,
                from_state, to_state, result, detail, created_at
            ) VALUES (?, ?, 'agent', NULL, NULL, ?, 'done', 'Prepared inert proposal.', ?)""",
            (pid, revision, state, now),
        )
        for cid in correction_ids:
            db.execute(
                """INSERT INTO improvement_proposal_evidence (
                    proposal_id, proposal_revision, correction_id
                ) VALUES (?, ?, ?)""",
                (pid, revision, cid),
            )
    return pid


async def _call_approve(service, params: dict | None = None):
    approve_name = getattr(improvement_tools, "APPROVE", "improvement.approve")
    assert approve_name in ACTIONS, "improvement.approve is not registered"
    validated = ACTIONS[approve_name].prepare({} if params is None else params)
    return await runner_for_writes(service)._mutate(validated, ["h"])


def _seed_running_text(main, text: str, *, channel: str = "web", msg_id: str = "ev-1"):
    async def run():
        if channel == "web":
            ev = replace(web_event(msg_id), text=text)
        else:
            ev = ChannelEvent(
                channel="imessage",
                external_thread="chat-1",
                external_message_id=msg_id,
                sent_at=datetime(2026, 12, 21, 13, 0, tzinfo=UTC),
                text=text,
                presentation=Presentation(format="plain_text", verbosity="short"),
            )
        receipt = await main.enqueue(ev)
        assert receipt.state == "accepted"
        await running(main, receipt.id)
        return receipt.id

    return run()


# ---- 1. MCP tool schema and no-duplicate-authority contract ----


def test_approve_action_registered_with_closed_empty_schema_forbidding_forged_fields():
    assert "improvement.approve" in ACTIONS
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    dispatched = []

    async def mutate(validated, headers):
        dispatched.append(validated.name)
        return {"ok": True}

    headers = tools.begin_main("c", mutate)[0]["headers"]
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)
    with TestClient(app, headers=headers) as client:
        is_err, desc = mcp_call(client, NM_DESCRIBE, {"name": "improvement.approve"})
        assert is_err is False
        assert desc["kind"] == "write"
        schema = desc["params_schema"]
        assert schema["additionalProperties"] is False
        assert schema["properties"] == {}
        assert schema["required"] == []

        for forged in (
            {"proposal_id": "IMP-001"},
            {"id": "IMP-001"},
            {"revision": 1},
            {"proposal_id": "IMP-001", "revision": 1},
            {"command": "approve IMP-001 r1"},
            {"event_id": "ev-1"},
            {"channel": "web"},
            {"text": "approve IMP-001 r1"},
            {"base_revision": REV_1},
            {"after_document": "forged"},
        ):
            err, body = mcp_call(
                client,
                NM_WRITE,
                {"action": "improvement.approve", "params": forged},
            )
            assert err is True and body["error"]["code"] == "invalid_params", (
                forged,
                body,
            )
    assert dispatched == []


# ---- 2. Valid exact approval table (web & iMessage, add & update) ----


@pytest.mark.parametrize("channel", ["web", "imessage"])
@pytest.mark.parametrize(
    "raw_text",
    [
        "approve IMP-001 r1",
        "approve imp-001 r1",
        "APPROVE IMP-001 R1",
        "  approve IMP-001 r1  ",
        "\t\r\nApprove imp-001 r1\r\n ",
    ],
)
def test_exact_valid_approval_adds_memory_entry_transitions_and_audits(
    monkeypatch, channel, raw_text
):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def check():
        main, service, *_ = await setup()
        corr = await _record_corr(main, "pref.ticket-expand", area="memory")
        _seed_memory_proposal(
            public_id="IMP-001",
            target_name="preferences",
            before_document=None,
            after_document="Keep full ticket bodies expanded in replies.",
            base_revision=REV_1,
            correction_ids=(corr.id,),
        )
        improvements.transition_correction(corr.public_id, "linked")

        ev_id = await _seed_running_text(
            main, raw_text, channel=channel, msg_id=f"ok-{channel}"
        )
        receipt = await _call_approve(service)
        assert "error" not in receipt, receipt
        assert receipt["proposal_id"] == "IMP-001"
        assert receipt["revision"] == 1
        assert receipt["state"] == "applied"
        assert receipt["target_kind"] == "memory"
        assert receipt["target_name"] == "preferences"
        assert receipt["operation"] == "add"
        assert receipt["memory_kind"] == "preferences"
        assert receipt["memory_id"] is not None
        assert receipt["memory_revision"] == zeta.revision
        assert receipt["target_revision_before"] == REV_1
        assert receipt["target_revision_after"] == zeta.revision
        assert receipt["operator_event_id"] == ev_id
        assert receipt["audit_id"]
        assert receipt["already_applied"] is False

        # Append-only transitions: created(pending) -> approved -> applying -> applied.
        detail = improvements.get_proposal("IMP-001")
        assert detail is not None
        assert detail["state"] == "applied"
        assert detail["memory"] == {
            "entry_id": receipt["memory_id"],
            "revision": zeta.revision,
        }
        states = [
            (t["from_state"], t["to_state"], t["actor"], t["result"])
            for t in detail["transitions"]
        ]
        assert states == [
            (None, "pending", "agent", "done"),
            ("pending", "approved", "operator", "done"),
            ("approved", "applying", "system", "done"),
            ("applying", "applied", "system", "done"),
        ]
        for tr in detail["transitions"][1:]:
            assert tr["operator_event_id"] == ev_id
            assert tr["audit_id"] == receipt["audit_id"]

        # Linked correction resolved; entry visible via existing Memory view seam.
        assert improvements.get_correction(corr.public_id).state == "resolved"
        assert len(zeta.updates) == 1
        assert zeta.updates[0] == {
            "project_id": PROJECT,
            "revision": REV_1,
            "mutation": {
                "format": 2,
                "op": "add",
                "kind": "preferences",
                "content": "Keep full ticket bodies expanded in replies.",
            },
        }
        mem_overview = await Memory(None, None).overview()
        pref_kind = next(k for k in mem_overview["kinds"] if k["key"] == "preferences")
        assert [e["id"] for e in pref_kind["entries"]] == [receipt["memory_id"]]

        # Audit rows: dispatched + result(done) with fixed metadata-only summary.
        audits = rows(
            "SELECT id,type,tool,summary,result FROM audit_events WHERE tool='improvement.approve' ORDER BY rowid"
        )
        assert [(a["type"], a["result"]) for a in audits] == [
            ("dispatched", None),
            ("result", "done"),
        ]
        assert audits[0]["id"] == f"{receipt['audit_id']}:dispatched"
        assert audits[1]["id"] == f"{receipt['audit_id']}:result"

        # Activity lifecycle event emitted with metadata only.
        assert len(published) == 1
        assert published[0]["source"] == "agent"
        assert published[0]["kind"] == "improvement_applied"
        assert published[0]["extra"]["proposal_id"] == "IMP-001"
        assert published[0]["extra"]["state"] == "applied"
        assert published[0]["extra"]["target_kind"] == "memory"
        assert published[0]["extra"]["proposal_revision"] == 1

    asyncio.run(within(check()))


def test_exact_valid_approval_updates_existing_memory_entry(monkeypatch):
    zeta = StatefulFakeZeta(
        revision=REV_1,
        entries={
            ENTRY_1: {
                "kind": "preferences",
                "body": "Old preference body.",
                "automatic": False,
                "accepted": True,
            }
        },
    )
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(
            public_id="IMP-002",
            target_name=f"preferences:{ENTRY_1}",
            before_document="Old preference body.",
            after_document="Updated concise preference body.",
            base_revision=REV_1,
        )
        ev_id = await _seed_running_text(main, "approve IMP-002 r1", msg_id="upd-1")
        receipt = await _call_approve(service)
        assert "error" not in receipt, receipt
        assert receipt["operation"] == "update"
        assert receipt["memory_id"] == ENTRY_1
        assert receipt["memory_revision"] == zeta.revision
        assert receipt["operator_event_id"] == ev_id
        assert zeta.entries[ENTRY_1]["body"] == "Updated concise preference body."
        assert zeta.updates == [
            {
                "project_id": PROJECT,
                "revision": REV_1,
                "mutation": {
                    "format": 2,
                    "op": "update",
                    "target": ENTRY_1,
                    "content": "Updated concise preference body.",
                },
            }
        ]
        # Verify the existing /agent/api/memory HTTP view sees the updated entry.
        app = FastAPI()
        app.include_router(router)
        app.state.memory = Memory(None, None)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client:
            entry_resp = await client.get(f"/agent/api/memory/entries/{ENTRY_1}")
            assert entry_resp.status_code == 200
            assert entry_resp.json()["body"] == "Updated concise preference body."

    asyncio.run(within(check()))


# ---- 3. Near-miss table tests (all fail closed, write nothing) ----


@pytest.mark.parametrize(
    "near_miss",
    [
        "yes approve IMP-001 r1",
        "please approve IMP-001 r1",
        "approve IMP-001 r1 please",
        "approve IMP-001 r1.",
        "approve IMP-001 r1!",
        "approve IMP-001 r1?",
        "approve IMP-001 r1,",
        '"approve IMP-001 r1"',
        "'approve IMP-001 r1'",
        "approve  IMP-001 r1",
        "approve IMP-001  r1",
        "approve\tIMP-001 r1",
        "approve\nIMP-001 r1",
        "approve\rIMP-001 r1",
        "\u00a0approve IMP-001 r1",
        "approve IMP-001 r1\u00a0",
        "\u200bapprove IMP-001 r1",
        "approve IMP-001 r1\u200b",
        "\u3000approve IMP-001 r1",
        "\x0bapprove IMP-001 r1",
        "\x0capprove IMP-001 r1",
        "approve IMP-001 r1\x00",
        "approve \u0130MP-001 r1",
        "approv\u0131 IMP-001 r1",
        '[in reply to your message: "self-improvement review"]\napprove IMP-001 r1',
        "[in reply to my message without text]\napprove IMP-001 r1",
        '[tapback: love on your message: "approve IMP-001 r1"]',
        "approve IMP-001 r1\napprove IMP-002 r1",
        "approve IMP-001 r1 https://example.com",
        "merge IMP-001 abcdef1",
        "rollback IMP-001",
        "reject IMP-001 r1",
        "approve IMP-001 r0",
        "approve IMP-001 r01",
        "approve IMP-001 1",
        "approve IMP-001 v1",
        "approve IMP-1 r1",
        "approve COR-001 r1",
        "",
        "   \t\r\n  ",
    ],
)
def test_near_miss_operator_texts_fail_closed_and_write_nothing(monkeypatch, near_miss):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-001", base_revision=REV_1)
        await _seed_running_text(main, near_miss, msg_id="nm-1")
        result = await _call_approve(service)
        assert result.get("error") in ("approval_text_mismatch", "not_found"), (
            near_miss,
            result,
        )
        detail = improvements.get_proposal("IMP-001")
        assert detail["state"] == "pending"
        assert len(detail["transitions"]) == 1
        assert zeta.calls == []
        assert zeta.updates == []
        assert published == []

    asyncio.run(within(check()))


# ---- 4. Non-operator, joined, tapback, forged, non-memory, and structural refusals ----


def test_non_operator_joined_tapback_and_forged_events_refused_with_no_writes(
    monkeypatch,
):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-001", base_revision=REV_1)

        # 1. No active event.
        res = await _call_approve(service)
        assert res["error"] == "no_active_event"

        # 2. Host event with exact command text inside its stored text column.
        host_rcpt = await main.enqueue_host_event(
            "watch_hit", {"payload": "approve IMP-001 r1"}, "k-host"
        )
        with closing(connect("agent")) as db, db:
            db.execute(
                "UPDATE main_thread_events SET text='approve IMP-001 r1' WHERE id=?",
                (host_rcpt.id,),
            )
        await running(main, host_rcpt.id)
        assert (await _call_approve(service))["error"] == "not_operator_event"
        await main.transition(host_rcpt.id, "completed", "completed")

        # 3. Tapback-started iMessage event (even if text tampered to exact command).
        tap_ev = ChannelEvent(
            channel="imessage",
            external_thread="chat-1",
            external_message_id=f"{TAPBACK_PREFIX}abc123",
            sent_at=datetime(2026, 12, 21, 13, 1, tzinfo=UTC),
            text="approve IMP-001 r1",
            presentation=Presentation(format="plain_text", verbosity="short"),
        )
        tap_rcpt = await main.enqueue(tap_ev)
        await running(main, tap_rcpt.id)
        assert (await _call_approve(service))["error"] == "approval_text_mismatch"
        await main.transition(tap_rcpt.id, "completed", "completed")

        # 4. Joined iMessage burst (head text is exact command, second text joined).
        t1 = await main.enqueue(
            ChannelEvent(
                channel="imessage",
                external_thread="chat-1",
                external_message_id="burst-1",
                sent_at=datetime(2026, 12, 21, 13, 2, tzinfo=UTC),
                text="approve IMP-001 r1",
                presentation=Presentation(format="plain_text", verbosity="short"),
            )
        )
        await main.enqueue(
            ChannelEvent(
                channel="imessage",
                external_thread="chat-1",
                external_message_id="burst-2",
                sent_at=datetime(2026, 12, 21, 13, 2, 1, tzinfo=UTC),
                text="wait actually no",
                presentation=Presentation(format="plain_text", verbosity="short"),
            )
        )
        claimed = await main.claim_next()
        assert claimed.id == t1.id and len(claimed.joined) == 1
        await main.transition(claimed.id, "running")
        assert (await _call_approve(service))["error"] == "joined_event_refused"
        await main.transition(claimed.id, "completed", "completed")

        # 5. Forged in-memory Delivery.text while DB text is non-approval prose.
        web_id = await _seed_running_text(main, "sounds interesting", msg_id="forged-1")
        active = await main.active()
        forged_delivery = replace(active, text="approve IMP-001 r1")
        with pytest.raises(ImprovementError) as exc:
            improvements.begin_memory_approval(forged_delivery)
        assert exc.value.code == "approval_text_mismatch"

        # 6. Fabricated ActiveEvent not in main_thread_events.
        with pytest.raises(ImprovementError) as exc2:
            improvements.begin_memory_approval(
                ActiveEvent("nonexistent", "web", "2026-12-21T13:00:00+00:00")
            )
        assert exc2.value.code == "no_active_event"
        await main.transition(web_id, "completed", "completed")

        # Proposal untouched, zero memory calls, zero activity events.
        detail = improvements.get_proposal("IMP-001")
        assert detail["state"] == "pending"
        assert len(detail["transitions"]) == 1
        assert zeta.calls == []
        assert published == []

    asyncio.run(within(check()))


@pytest.mark.parametrize("target_kind", ["skill", "role", "prompt", "code"])
def test_non_memory_proposals_refused_in_s4_with_zero_writes(monkeypatch, target_kind):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(
            public_id="IMP-010",
            target_kind=target_kind,
            target_name="code-review",
            state="pending",
            approval_command="approve IMP-010 r1",
            base_revision=REV_1,
        )
        await _seed_running_text(main, "approve IMP-010 r1", msg_id=f"nm-{target_kind}")
        res = await _call_approve(service)
        assert res["error"] == "unsupported_target_kind"
        detail = improvements.get_proposal("IMP-010")
        assert detail["state"] == "pending"
        assert len(detail["transitions"]) == 1
        assert zeta.calls == []

    asyncio.run(within(check()))


def test_stale_revision_tampered_hash_and_invalid_memory_targets_write_nothing(
    monkeypatch,
):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)

    async def check():
        main, service, *_ = await setup()
        # Proposal at r2: command for r1 is stale.
        _seed_memory_proposal(
            public_id="IMP-020",
            revision=2,
            approval_command="approve IMP-020 r2",
            base_revision=REV_1,
        )
        ev1 = await _seed_running_text(main, "approve IMP-020 r1", msg_id="stale-r1")
        assert (await _call_approve(service))["error"] == "stale_revision"
        await main.transition(ev1, "completed", "completed")

        # Tampered content_hash.
        _seed_memory_proposal(
            public_id="IMP-021",
            content_hash="0" * 64,
            base_revision=REV_1,
        )
        ev2 = await _seed_running_text(main, "approve IMP-021 r1", msg_id="bad-hash")
        assert (await _call_approve(service))["error"] == "content_hash_mismatch"
        await main.transition(ev2, "completed", "completed")

        # Structural memory target refusals.
        bad_specs = [
            ("IMP-022", {"target_name": "legacy"}),
            (
                "IMP-023",
                {"target_name": "preferences", "before_document": "unexpected"},
            ),
            (
                "IMP-024",
                {"target_name": f"preferences:{ENTRY_1}", "before_document": None},
            ),
            ("IMP-025", {"base_revision": None}),
            ("IMP-026", {"base_revision": "not-64-hex"}),
            ("IMP-027", {"after_document": "x" * 4097}),
        ]
        for pid, overrides in bad_specs:
            _seed_memory_proposal(public_id=pid, **overrides)
            ev = await _seed_running_text(
                main, f"approve {pid} r1", msg_id=f"bad-{pid}"
            )
            res = await _call_approve(service)
            assert "error" in res, (pid, res)
            assert improvements.get_proposal(pid)["state"] == "pending"
            assert len(improvements.get_proposal(pid)["transitions"]) == 1
            await main.transition(ev, "completed", "completed")

        assert zeta.calls == []

    asyncio.run(within(check()))


# ---- 5. Stale base, zeta CAS conflict, zeta errors, and await-point cancellation ----


@pytest.mark.parametrize(
    ("scenario", "expected_state", "expected_result", "expected_error", "expect_write"),
    [
        ("overview_stale_rev", "needs_revision", "stale", "conflict", False),
        ("update_entry_missing", "needs_revision", "stale", "conflict", False),
        ("update_body_drifted", "needs_revision", "stale", "conflict", False),
        ("zeta_cas_conflict", "needs_revision", "stale", "conflict", True),
        ("zeta_op_rejected", "needs_revision", "stale", "conflict", True),
        ("zeta_secret_refused", "failed", "failed", "secret_refused", True),
        ("overview_unavailable", "blocked", "failed", "engine_unavailable", False),
        ("write_unavailable", "blocked", "unknown", "outcome_unknown", True),
    ],
)
def test_live_recheck_and_zeta_error_transitions_never_report_applied(
    monkeypatch,
    scenario,
    expected_state,
    expected_result,
    expected_error,
    expect_write,
):
    is_update = scenario in ("update_entry_missing", "update_body_drifted")
    entries = {}
    if scenario == "update_body_drifted":
        entries[ENTRY_1] = {"kind": "preferences", "body": "Someone edited this body."}
    start_rev = REV_STALE if scenario == "overview_stale_rev" else REV_1
    zeta = StatefulFakeZeta(revision=start_rev, entries=entries)
    if scenario == "zeta_cas_conflict":
        zeta.faults["project_memory_update"] = _rejected(
            -32009,
            code="stale_project_memory_revision",
            reason="stale_project_memory_revision",
        )
    elif scenario == "zeta_op_rejected":
        zeta.faults["project_memory_update"] = _rejected(
            -32602, code="invalid_params", reason="operation_rejected"
        )
    elif scenario == "zeta_secret_refused":
        zeta.faults["project_memory_update"] = _rejected(
            -32602, code="invalid_params", reason="secret_refused"
        )
    elif scenario == "overview_unavailable":
        zeta.faults["project_show"] = _rejected(-32000)
    elif scenario == "write_unavailable":
        zeta.faults["project_memory_update"] = _rejected(-32000)

    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def check():
        main, service, *_ = await setup()
        corr = await _record_corr(main, f"err.{scenario}", area="memory")
        _seed_memory_proposal(
            public_id="IMP-030",
            target_name=f"preferences:{ENTRY_1}" if is_update else "preferences",
            before_document="Original body." if is_update else None,
            after_document="New body.",
            base_revision=REV_1,
            correction_ids=(corr.id,),
        )
        improvements.transition_correction(corr.public_id, "linked")
        await _seed_running_text(main, "approve IMP-030 r1", msg_id=f"sc-{scenario}")

        res = await _call_approve(service)
        assert res.get("error") == expected_error, res
        assert bool(zeta.updates) is expect_write

        detail = improvements.get_proposal("IMP-030")
        assert detail["state"] == expected_state
        assert detail["state"] != "applied"
        assert detail["transitions"][-1]["from_state"] == "applying"
        assert detail["transitions"][-1]["to_state"] == expected_state
        assert detail["transitions"][-1]["result"] == expected_result

        # Hard failed releases evidence back to pending; active states keep linked.
        expected_corr_state = "pending" if expected_state == "failed" else "linked"
        assert improvements.get_correction(corr.public_id).state == expected_corr_state

        # Metadata-only improvement_failed activity event emitted.
        assert len(published) == 1
        assert published[0]["kind"] == "improvement_failed"
        assert published[0]["extra"]["state"] == expected_state

        # Audit result matches stale / unknown / failed.
        audits = rows(
            "SELECT type,result FROM audit_events WHERE tool='improvement.approve' ORDER BY rowid"
        )
        expected_audit = {
            "conflict": "stale",
            "outcome_unknown": "unknown",
        }.get(expected_error, "failed")
        assert audits == [
            {"type": "dispatched", "result": None},
            {"type": "result", "result": expected_audit},
        ]

        # Replaying approve IMP-030 r1 MUST fail closed and make zero extra memory writes.
        prior_updates = len(zeta.updates)
        replay = await _call_approve(service)
        assert "error" in replay
        assert len(zeta.updates) == prior_updates

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    "cancel_at", ["begin", "overview", "change", "finish", "activity"]
)
def test_cancellation_at_every_await_preserves_invariants_and_audits_unknown(
    monkeypatch, cancel_at
):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []

    def emit(payload):
        if cancel_at == "activity":
            raise asyncio.CancelledError
        published.append(payload)

    monkeypatch.setattr(automations, "emit_activity_event", emit)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-040", base_revision=REV_1)
        await _seed_running_text(main, "approve IMP-040 r1", msg_id=f"c-{cancel_at}")
        runner = runner_for_writes(service)

        with monkeypatch.context() as mp:
            if cancel_at == "begin":
                mp.setattr(
                    improvements,
                    "begin_memory_approval",
                    lambda *a, **kw: (_ for _ in ()).throw(asyncio.CancelledError()),
                )
            elif cancel_at == "overview":

                async def cancel_overview():
                    raise asyncio.CancelledError

                mp.setattr(runner.memory, "overview", cancel_overview)
            elif cancel_at == "change":

                async def cancel_change(*a, **kw):
                    raise asyncio.CancelledError

                mp.setattr(runner.memory, "change", cancel_change)
            elif cancel_at == "finish":
                mp.setattr(
                    improvements,
                    "finish_memory_approval",
                    lambda *a, **kw: (_ for _ in ()).throw(asyncio.CancelledError()),
                )

            with pytest.raises(asyncio.CancelledError):
                await _call_approve(service)

        audits = rows(
            "SELECT type,result FROM audit_events WHERE tool='improvement.approve' ORDER BY rowid"
        )
        assert audits == [
            {"type": "dispatched", "result": None},
            {"type": "result", "result": "unknown"},
        ]

        detail = improvements.get_proposal("IMP-040")
        if cancel_at == "begin":
            assert detail["state"] == "pending"
            assert zeta.updates == []
        elif cancel_at in ("overview", "change", "finish"):
            assert detail["state"] == "applying"
            # Restart + replay refuses with outcome_unknown and writes nothing more.
            improvements.initialize()
            replay = await _call_approve(service)
            assert replay["error"] == "outcome_unknown"
        else:
            # Post-commit activity cancellation leaves applied state intact; replay is idempotent.
            assert detail["state"] == "applied"
            monkeypatch.setattr(automations, "emit_activity_event", published.append)
            replay = await _call_approve(service)
            assert replay["state"] == "applied" and replay["already_applied"] is True
            assert len(zeta.updates) == 1

    asyncio.run(within(check()))


# ---- 6. Duplicate/restart idempotency, concurrency, and conflicting replay ----


def test_duplicate_restart_concurrent_and_conflicting_replay(monkeypatch):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-050", base_revision=REV_1)
        ev1 = await _seed_running_text(main, "approve IMP-050 r1", msg_id="dup-1")

        # Concurrent calls while apply is in flight: exactly one writes to memory.
        entered = asyncio.Event()
        release = asyncio.Event()
        runner = runner_for_writes(service)
        real_change = runner.memory.change

        async def gated_change(*args, **kwargs):
            entered.set()
            await asyncio.wait_for(release.wait(), 3)
            return await real_change(*args, **kwargs)

        monkeypatch.setattr(runner.memory, "change", gated_change)
        first_task = asyncio.create_task(_call_approve(service))
        await asyncio.wait_for(entered.wait(), 2)
        concurrent_res = await _call_approve(service)
        assert concurrent_res["error"] == "outcome_unknown"
        release.set()
        first = await first_task
        assert first["state"] == "applied" and first["already_applied"] is False
        assert len(zeta.updates) == 1

        # Same active event retry returns exact first receipt, zero new writes/transitions/activity.
        same_ev_retry = await _call_approve(service)
        assert same_ev_retry["already_applied"] is True
        assert same_ev_retry["memory_id"] == first["memory_id"]
        assert same_ev_retry["memory_revision"] == first["memory_revision"]
        assert same_ev_retry["operator_event_id"] == ev1
        assert same_ev_retry["transition_id"] == first["transition_id"]
        assert len(zeta.updates) == 1
        assert len(published) == 1

        # Full restart + new operator event repeating exact command is also idempotent.
        await main.transition(ev1, "completed", "completed")
        improvements.initialize()
        reopened = await MainThread.open()
        stub_admission(reopened)
        service.thread = reopened
        ev2 = await _seed_running_text(reopened, "approve IMP-050 r1", msg_id="dup-2")
        assert ev2 != ev1
        after_restart = await _call_approve(service)
        assert after_restart["already_applied"] is True
        assert after_restart["operator_event_id"] == ev1
        assert after_restart["memory_id"] == first["memory_id"]
        assert after_restart["memory_revision"] == first["memory_revision"]
        assert len(zeta.updates) == 1
        assert len(improvements.get_proposal("IMP-050")["transitions"]) == 4

        # Conflicting direct completion replay is refused.
        claim = improvements.MemoryApprovalClaim(
            proposal_db_id=improvements.get_proposal("IMP-050")["seq"],
            proposal_id="IMP-050",
            revision=1,
            target_kind="memory",
            target_name="preferences",
            content_hash=improvements.get_proposal("IMP-050")["content_hash"],
            base_revision=REV_1,
            operation="add",
            memory_kind="preferences",
            memory_target=None,
            before_content=None,
            content="Show full ticket body without collapsing sections.",
            operator_event_id=ev1,
            audit_id=first["audit_id"],
            approved_transition_id=2,
            applying_transition_id=3,
        )
        with pytest.raises(ImprovementError) as conflict_exc:
            improvements.finish_memory_approval(
                claim,
                outcome="failed",
                result="failed",
                detail="conflicting replay",
            )
        assert conflict_exc.value.code == "invalid_state"
        assert improvements.get_proposal("IMP-050")["state"] == "applied"

    asyncio.run(within(check()))


# ---- 7. Activity publish failure isolation + zero private-data leakage ----


def test_activity_publish_failure_and_zero_private_data_leakage(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    sentinels = [
        "SENTINEL-CORRECTION-SUMMARY",
        "SENTINEL-CORRECTION-EXPECTED",
        "SENTINEL-PROPOSAL-TITLE",
        "SENTINEL-PROPOSAL-RATIONALE",
        "SENTINEL-MEMORY-BODY",
        "SENTINEL-RAW-OPERATOR-TEXT",
        "host-private.example.ts.net",
        "acct-private-998877",
    ]
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []

    def failing_emit(payload):
        published.append(payload)
        raise RuntimeError(f"activity down {sentinels[0]}")

    monkeypatch.setattr(automations, "emit_activity_event", failing_emit)

    async def check():
        main, service, *_ = await setup()
        corr = await _record_corr(
            main,
            "priv.check",
            area="memory",
            summary=sentinels[0],
            expected=sentinels[1],
            raw_text=sentinels[5],
        )
        _seed_memory_proposal(
            public_id="IMP-060",
            target_name="preferences",
            title=sentinels[2],
            rationale=f"{sentinels[3]} {sentinels[6]} {sentinels[7]}",
            before_document=None,
            after_document=sentinels[4],
            base_revision=REV_1,
            correction_ids=(corr.id,),
        )
        improvements.transition_correction(corr.public_id, "linked")
        await _seed_running_text(main, "approve IMP-060 r1", msg_id="priv-1")

        # Activity publish failure never drops committed applied state.
        receipt = await _call_approve(service)
        assert receipt["state"] == "applied"
        assert improvements.get_proposal("IMP-060")["state"] == "applied"
        assert len(published) == 1

        audit_text = json.dumps(rows("SELECT summary,result FROM audit_events"))
        activity_text = json.dumps(published)
        receipt_text = json.dumps(receipt)
        combined = f"{audit_text}\n{activity_text}\n{receipt_text}\n{caplog.text}"
        for secret in sentinels:
            assert secret not in combined, (secret, combined)
        # Approval command literal must not leak into activity or audit summaries.
        assert "approve IMP-060 r1" not in activity_text
        assert "approve IMP-060 r1" not in audit_text

    asyncio.run(within(check()))


# ---- 8. SQLite atomicity + S3 schema migration ----


def test_sqlite_phase1_failure_rolls_back_atomically_with_zero_memory_writes(
    monkeypatch,
):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-070", base_revision=REV_1)
        await _seed_running_text(main, "approve IMP-070 r1", msg_id="atom-1")
        with closing(connect("agent")) as db, db:
            db.execute(
                """CREATE TRIGGER fail_applying
                   BEFORE UPDATE OF state ON improvement_proposals
                   WHEN NEW.state = 'applying'
                   BEGIN SELECT RAISE(ABORT, 'simulated phase1 failure'); END"""
            )
        try:
            with pytest.raises(
                sqlite3.IntegrityError, match="simulated phase1 failure"
            ):
                await _call_approve(service)
            detail = improvements.get_proposal("IMP-070")
            assert detail["state"] == "pending"
            assert len(detail["transitions"]) == 1
            assert zeta.calls == []
        finally:
            with closing(connect("agent")) as db, db:
                db.execute("DROP TRIGGER fail_applying")

    asyncio.run(within(check()))


def test_migrate_s3_proposals_table_preserves_all_rows_and_enables_applying():
    """Upgrading a pre-S4 DB lacking 'applying' in CHECK preserves every FK child row."""
    with closing(connect("agent")) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        with db:
            db.execute("DROP TABLE IF EXISTS improvement_transitions")
            db.execute("DROP TABLE IF EXISTS improvement_batch_items")
            db.execute("DROP TABLE IF EXISTS improvement_batches")
            db.execute("DROP TABLE IF EXISTS improvement_proposal_evidence")
            db.execute("DROP TABLE IF EXISTS improvement_proposal_revisions")
            db.execute("DROP TABLE IF EXISTS improvement_proposals")
            db.execute(
                """CREATE TABLE improvement_proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    public_id TEXT NOT NULL UNIQUE,
                    current_revision INTEGER NOT NULL DEFAULT 1 CHECK (current_revision >= 1),
                    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN (
                        'pending', 'needs_revision', 'blocked', 'blocked_engine_feature',
                        'approved', 'review_ready', 'applied', 'failed', 'rolled_back', 'dismissed'
                    )),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    terminal_at TEXT,
                    CHECK (
                        (state IN (
                            'pending', 'needs_revision', 'blocked', 'blocked_engine_feature',
                            'approved', 'review_ready'
                        ) AND terminal_at IS NULL)
                        OR (state IN ('applied', 'failed', 'rolled_back', 'dismissed') AND terminal_at IS NOT NULL)
                    )
                )"""
            )
        db.execute("PRAGMA foreign_keys=ON")

    # Recreate child tables with the old parent table still lacking 'applying', then seed a row.
    with closing(connect("agent")) as db, db:
        for stmt in improvements._SCHEMA:
            if "CREATE TABLE IF NOT EXISTS improvement_proposals (" not in stmt:
                db.execute(stmt)
    _seed_memory_proposal(public_id="IMP-080", base_revision=REV_1)
    assert improvements.get_proposal("IMP-080") is not None

    # initialize() migrates the CHECK constraint without losing revisions or transitions.
    improvements.initialize()
    detail = improvements.get_proposal("IMP-080")
    assert detail is not None
    assert detail["state"] == "pending"
    assert len(detail["transitions"]) == 1
    with closing(connect("agent")) as db, db:
        db.execute(
            "UPDATE improvement_proposals SET state='applying' WHERE public_id='IMP-080'"
        )
    assert improvements.get_proposal("IMP-080")["state"] == "applying"


# ---- 9. Mutation-sensitive invariant proofs ----


def test_mutation_sensitive_exact_text_equality_and_revision_cas_guards(monkeypatch):
    """Proves weakening exact-text equality or revision CAS is immediately caught."""
    # Part A: Exact-text equality guard catches relaxed substring/whitespace/punctuation matches.
    expected = "approve IMP-001 r1"
    for weakened_candidate in (
        "approve IMP-001 r1.",
        "approve  IMP-001 r1",
        "ok approve IMP-001 r1",
        "approve IMP-001 r1 ok",
        "\u00a0approve IMP-001 r1",
    ):
        # A weakened parser that strips punctuation or collapses spaces or uses `in` would accept these;
        # the real parser must reject every single one.
        with pytest.raises(ImprovementError) as exc:
            improvements.parse_approval_command(weakened_candidate)
        assert exc.value.code == "approval_text_mismatch", weakened_candidate
    assert improvements.parse_approval_command(expected)[:2] == ("IMP-001", 1)

    # Part B: Revision CAS guard — if live memory moved from REV_1 to REV_2,
    # the host MUST NOT rebase to overview["revision"] (REV_2) and write!
    zeta = StatefulFakeZeta(revision=REV_2)
    _bind_fake_zeta(monkeypatch, zeta)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-090", base_revision=REV_1)
        ev1 = await _seed_running_text(main, "approve IMP-090 r1", msg_id="mut-cas-1")
        res = await _call_approve(service)
        assert res["error"] == "conflict"
        # Crucially: zero updates sent (never rebased to REV_2!).
        assert zeta.updates == []
        assert improvements.get_proposal("IMP-090")["state"] == "needs_revision"
        await main.transition(ev1, "completed", "completed")

        # Even if overview matches REV_1 when checked, a concurrent write right before
        # project_memory_update MUST fail via server-side CAS with claim.base_revision (REV_1).
        zeta2 = StatefulFakeZeta(revision=REV_1)

        def race_after_overview(fake, params):
            # Advance revision right as project_memory_update arrives — simulates concurrent writer.
            fake.revision = REV_2

        zeta2.faults["project_memory_update"] = race_after_overview
        _bind_fake_zeta(monkeypatch, zeta2)
        _seed_memory_proposal(public_id="IMP-091", base_revision=REV_1)
        await _seed_running_text(main, "approve IMP-091 r1", msg_id="mut-cas-2")
        res2 = await _call_approve(service)
        assert res2["error"] == "conflict"
        assert len(zeta2.updates) == 1
        assert zeta2.updates[0]["revision"] == REV_1
        assert improvements.get_proposal("IMP-091")["state"] == "needs_revision"

    asyncio.run(within(check()))


# ---- 10. End-to-end S1 -> S3 -> S4 workflow preserving S3 schedule/delivery ----


def test_end_to_end_record_propose_digest_approve_and_memory_apply(monkeypatch):
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def check():
        main, service, *_ = await setup()
        corr = await _record_corr(
            main, "pref.no-collapse", area="memory", severity="high"
        )
        ev_rev = await _seed_running_text(main, "review improvements", msg_id="e2e-rev")
        batch = await call_propose(
            service,
            [
                {
                    "target_kind": "memory",
                    "target_name": "preferences",
                    "title": "Do not collapse ticket bodies",
                    "rationale": "Operator prefers full ticket details inline.",
                    "correction_ids": [corr.public_id],
                    "before_document": None,
                    "after_document": "Always show full ticket content without collapsing.",
                    "base_revision": REV_1,
                    "risk": "low",
                }
            ],
        )
        assert batch["created"] is True
        pid = batch["items"][0]["proposal_id"]
        cmd = batch["items"][0]["approval_command"]
        assert cmd == f"approve {pid} r1"
        msg = await runner_for_writes(service)._mutate(
            message_tool.prepare({"text": batch["message_text"]}), ["h"]
        )
        assert "id" in msg
        await main.transition(ev_rev, "completed", "completed")

        # Operator replies with exact approval command; one explicit approval applies to memory.
        await _seed_running_text(main, cmd, channel="imessage", msg_id="e2e-app")
        receipt = await _call_approve(service)
        assert receipt["state"] == "applied"
        assert receipt["proposal_id"] == pid
        assert receipt["memory_id"] in zeta.entries
        assert (
            zeta.entries[receipt["memory_id"]]["body"]
            == "Always show full ticket content without collapsing."
        )
        assert improvements.get_correction(corr.public_id).state == "resolved"
        assert [p["kind"] for p in published] == [
            "improvement_batch_ready",
            "improvement_applied",
        ]

    asyncio.run(within(check()))


# ---- 11. Additional adversarial coverage: relay/steered/states/wire/threads/activity ----


def test_relay_inactive_and_stored_command_or_secret_refusals(monkeypatch):
    monkeypatch.setattr(redaction, "_private", ["LIVE_SECRET_AFTER_DRAFT"])
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-100", base_revision=REV_1)

        # 1. Relay channel (synthetic row matching S1 relay policy test).
        ev_relay = await _seed_running_text(main, "approve IMP-100 r1", msg_id="rel-1")
        with closing(connect("agent")) as db, db:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute(
                "UPDATE main_thread_events SET channel='relay' WHERE id=?",
                (ev_relay,),
            )
        assert (await _call_approve(service))["error"] == "not_operator_event"
        with closing(connect("agent")) as db, db:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute(
                "UPDATE main_thread_events SET channel='web' WHERE id=?", (ev_relay,)
            )
        await main.transition(ev_relay, "completed", "completed")

        # 2. Completed event cannot approve.
        with pytest.raises(ImprovementError) as exc_done:
            improvements.begin_memory_approval(
                ActiveEvent(ev_relay, "web", "2026-12-21T13:00:00+00:00")
            )
        assert exc_done.value.code == "no_active_event"

        # 3. Queued (not active) event cannot approve.
        q_rcpt = await main.enqueue(
            replace(web_event("queued-1"), text="approve IMP-100 r1")
        )
        with pytest.raises(ImprovementError) as exc_q:
            improvements.begin_memory_approval(
                ActiveEvent(q_rcpt.id, "web", "2026-12-21T13:00:00+00:00")
            )
        assert exc_q.value.code == "no_active_event"
        await main.cancel(q_rcpt.id, channel="web", expect="queued")

        # 4. Stored NULL/empty approval_command or secret in after_document fail closed.
        _seed_memory_proposal(
            public_id="IMP-101",
            state="pending",
            approval_command="",
            base_revision=REV_1,
        )
        ev_null = await _seed_running_text(main, "approve IMP-101 r1", msg_id="null-c")
        assert (await _call_approve(service))["error"] == "approval_text_mismatch"
        await main.transition(ev_null, "completed", "completed")

        _seed_memory_proposal(
            public_id="IMP-102",
            after_document="contains LIVE_SECRET_AFTER_DRAFT inside",
            base_revision=REV_1,
        )
        ev_sec = await _seed_running_text(main, "approve IMP-102 r1", msg_id="sec-c")
        assert (await _call_approve(service))["error"] == "secret_detected"
        assert improvements.get_proposal("IMP-102")["state"] == "pending"
        assert len(improvements.get_proposal("IMP-102")["transitions"]) == 1
        await main.transition(ev_sec, "completed", "completed")

        assert zeta.calls == []

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    ("non_pending_state", "expected_error"),
    [
        ("needs_revision", "conflict"),
        ("blocked", "invalid_state"),
        ("blocked_engine_feature", "invalid_state"),
        ("approved", "invalid_state"),
        ("applying", "outcome_unknown"),
        ("review_ready", "invalid_state"),
        ("failed", "invalid_state"),
        ("rolled_back", "invalid_state"),
        ("dismissed", "invalid_state"),
    ],
)
def test_non_pending_memory_proposal_states_refused_with_zero_writes(
    monkeypatch, non_pending_state, expected_error
):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)

    async def check():
        main, service, *_ = await setup()
        _seed_memory_proposal(
            public_id="IMP-110",
            state=non_pending_state,
            approval_command="approve IMP-110 r1",
            base_revision=REV_1,
        )
        await _seed_running_text(main, "approve IMP-110 r1", msg_id="st-1")
        res = await _call_approve(service)
        assert res["error"] == expected_error
        detail = improvements.get_proposal("IMP-110")
        assert detail["state"] == non_pending_state
        assert len(detail["transitions"]) == 1
        assert zeta.calls == []

    asyncio.run(within(check()))


def test_blocking_sqlite_and_activity_run_off_event_loop_thread(monkeypatch):
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    observed: dict[str, int] = {}

    real_begin = improvements.begin_memory_approval
    real_verify = improvements.verify_applying_memory_approval
    real_finish = improvements.finish_memory_approval

    def wrap_begin(*args, **kwargs):
        observed["begin"] = threading.get_ident()
        return real_begin(*args, **kwargs)

    def wrap_verify(*args, **kwargs):
        observed["verify"] = threading.get_ident()
        return real_verify(*args, **kwargs)

    def wrap_finish(*args, **kwargs):
        observed["finish"] = threading.get_ident()
        return real_finish(*args, **kwargs)

    def wrap_emit(payload):
        observed["activity"] = threading.get_ident()

    monkeypatch.setattr(improvements, "begin_memory_approval", wrap_begin)
    monkeypatch.setattr(improvements, "verify_applying_memory_approval", wrap_verify)
    monkeypatch.setattr(improvements, "finish_memory_approval", wrap_finish)
    monkeypatch.setattr(automations, "emit_activity_event", wrap_emit)

    async def check():
        loop_tid = threading.get_ident()
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-120", base_revision=REV_1)
        await _seed_running_text(main, "approve IMP-120 r1", msg_id="thr-1")
        receipt = await _call_approve(service)
        assert receipt["state"] == "applied"
        assert set(observed) == {"begin", "verify", "finish", "activity"}
        for stage, tid in observed.items():
            assert tid != loop_tid, f"{stage} ran on the asyncio event loop thread"

    asyncio.run(within(check()))


def test_mid_await_db_drift_phase3_busy_and_malformed_write_reply(monkeypatch):
    async def check():
        main, service, *_ = await setup()

        # 1. DB state mutates between overview() and change() -> verify catches it before write.
        zeta1 = StatefulFakeZeta(revision=REV_1)
        _bind_fake_zeta(monkeypatch, zeta1)
        _seed_memory_proposal(public_id="IMP-130", base_revision=REV_1)
        ev1 = await _seed_running_text(main, "approve IMP-130 r1", msg_id="dr-1")
        runner = runner_for_writes(service)
        real_overview = runner.memory.overview

        async def drift_during_overview():
            result = await real_overview()
            with closing(connect("agent")) as db, db:
                db.execute(
                    "UPDATE improvement_proposals SET state='dismissed', terminal_at=updated_at WHERE public_id='IMP-130'"
                )
            return result

        with monkeypatch.context() as mp:
            mp.setattr(runner.memory, "overview", drift_during_overview)
            res = await _call_approve(service)
        assert res["error"] == "conflict"
        assert zeta1.updates == []
        await main.transition(ev1, "completed", "completed")

        # 2. Phase 3 DatabaseBusy after memory write -> outcome_unknown, never reports applied.
        zeta2 = StatefulFakeZeta(revision=REV_1)
        _bind_fake_zeta(monkeypatch, zeta2)
        _seed_memory_proposal(public_id="IMP-131", base_revision=REV_1)
        ev2 = await _seed_running_text(main, "approve IMP-131 r1", msg_id="dr-2")
        with monkeypatch.context() as mp:
            mp.setattr(
                improvements,
                "finish_memory_approval",
                lambda *a, **kw: (_ for _ in ()).throw(DatabaseBusy("busy")),
            )
            res2 = await _call_approve(service)
        assert res2["error"] == "outcome_unknown"
        assert improvements.get_proposal("IMP-131")["state"] == "applying"
        await main.transition(ev2, "completed", "completed")

        # 3. Malformed write reply (non-64-hex revision) -> outcome_unknown, blocked.
        zeta3 = StatefulFakeZeta(revision=REV_1)
        _bind_fake_zeta(monkeypatch, zeta3)
        _seed_memory_proposal(public_id="IMP-132", base_revision=REV_1)
        ev3 = await _seed_running_text(main, "approve IMP-132 r1", msg_id="dr-3")
        with monkeypatch.context() as mp:

            async def bad_change(*a, **kw):
                return {"revision": "not-hex", "entry_id": ENTRY_1}

            mp.setattr(runner.memory, "change", bad_change)
            res3 = await _call_approve(service)
        assert res3["error"] == "outcome_unknown"
        detail3 = improvements.get_proposal("IMP-132")
        assert detail3["state"] == "blocked"
        assert detail3["transitions"][-1]["result"] == "unknown"
        await main.transition(ev3, "completed", "completed")

        # 4. Missing schema kind fails with invalid_kind without calling project_memory_update.
        zeta4 = StatefulFakeZeta(revision=REV_1, kinds=("people", "threads"))
        _bind_fake_zeta(monkeypatch, zeta4)
        _seed_memory_proposal(
            public_id="IMP-133", target_name="preferences", base_revision=REV_1
        )
        ev4 = await _seed_running_text(main, "approve IMP-133 r1", msg_id="dr-4")
        res4 = await _call_approve(service)
        assert res4["error"] == "invalid_kind"
        assert zeta4.updates == []
        assert improvements.get_proposal("IMP-133")["state"] == "failed"
        await main.transition(ev4, "completed", "completed")

        # 5. Correction linked to another active proposal stays linked when one is applied.
        zeta5 = StatefulFakeZeta(revision=REV_1)
        _bind_fake_zeta(monkeypatch, zeta5)
        shared_corr = await _record_corr(main, "shared.pref", area="memory")
        _seed_memory_proposal(
            public_id="IMP-134",
            target_name="routines",
            base_revision=REV_1,
            correction_ids=(shared_corr.id,),
        )
        _seed_memory_proposal(
            public_id="IMP-135",
            target_name="preferences",
            base_revision=REV_1,
            correction_ids=(shared_corr.id,),
        )
        improvements.transition_correction(shared_corr.public_id, "linked")
        ev5 = await _seed_running_text(main, "approve IMP-134 r1", msg_id="dr-5")
        res5 = await _call_approve(service)
        assert res5["state"] == "applied"
        assert res5["memory_kind"] == "routines"
        assert improvements.get_correction(shared_corr.public_id).state == "linked"
        await main.transition(ev5, "completed", "completed")

    asyncio.run(within(check()))


def test_mcp_http_wire_and_activity_ingest_contract(monkeypatch):
    from nm_svc_activity import app as activity_app
    from nm_svc_activity import store as activity_store

    activity_store.initialize()
    zeta = StatefulFakeZeta(revision=REV_1)
    _bind_fake_zeta(monkeypatch, zeta)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def prepare_state():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-140", base_revision=REV_1)
        ev_id = await _seed_running_text(main, "approve IMP-140 r1", msg_id="wire-1")
        return main, service, ev_id

    main, service, ev_id = asyncio.run(within(prepare_state()))
    runner = runner_for_writes(service)
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    runner.tools = tools
    headers = tools.begin_main(main.conversation_id, runner._mutate)[0]["headers"]
    mcp_app = FastAPI()
    mcp_app.post(MCP_PATH)(tools.endpoint)
    with TestClient(mcp_app, headers=headers) as client:
        is_err, body = mcp_call(
            client, NM_WRITE, {"action": "improvement.approve", "params": {}}
        )
        assert is_err is False, body
        assert body["ok"] is True
        assert body["receipt"]["proposal_id"] == "IMP-140"
        assert body["receipt"]["state"] == "applied"
        assert body["receipt"]["operator_event_id"] == ev_id

    # Verify the emitted activity payload passes real services/activity ingest & dedupe.
    assert len(published) == 1
    with TestClient(activity_app.app) as act_client:
        first = act_client.post("/activity/api/events", json=published[0])
        second = act_client.post("/activity/api/events", json=published[0])
        assert first.status_code == 200 and first.json()["created"] is True
        assert second.status_code == 200 and second.json()["created"] is False
