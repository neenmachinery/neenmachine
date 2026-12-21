"""NM-267 S2: prompt provisioning, MCP tool contract, and host channel guardrails.

These tests verify deterministic prompt, schema, and host runtime contracts only.
Live model compliance with the capture prompt is probabilistic and not tested here.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT
from nm_svc_agent import message_tool, personal_tools, provision
from nm_svc_agent import personal_manager as pm
from nm_svc_agent.main_thread import ReplayTurn
from nm_svc_agent.steps import Call
from nm_svc_agent.tools import MCP_PATH, NM_DESCRIBE, NM_QUERY, NM_WRITE, Tools
from test_native_agent_imessage import Clock, setup, within
from test_native_agent_main_api import mounted
from test_native_agent_main_authority import CHANNELS, HeldPeer, call_mcp, finish, start
from test_native_agent_main_runner import run_peer
from test_native_agent_main_thread import inbound, rows
from test_native_agent_media import drain, project, runner_for_writes, running


def _mcp_post(client: TestClient, tool: str, arguments: dict) -> dict:
    frame = {
        "id": 1,
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    response = client.post(MCP_PATH, json=frame)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    body = json.loads(result["content"][0]["text"])
    assert result["isError"] is (isinstance(body, dict) and "error" in body)
    return body


@asynccontextmanager
async def _active_channel_turn(peer: HeldPeer, path: Path, channel: str):
    """Open MainThread + real Tools MCP endpoint inside an active web/iMessage turn."""
    pm.initialize()
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    published: list[str] = []
    async with start(peer, path, tools, channel, published) as (
        main,
        item,
        runner,
        task,
    ):
        yield main, item, runner, task, tools, published


async def _mcp_write(tools: Tools, action: str, params: dict) -> dict:
    return await call_mcp(
        tools,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": NM_WRITE,
                "arguments": {"action": action, "params": params},
            },
        },
    )


def _assert_channel_send_envelope(peer: HeldPeer, channel: str) -> None:
    sends = [params for method, params in peer.calls if method == "send"]
    assert sends
    for send in sends:
        assert "delivery_tool_policy" not in send
        ctx = send["host_context"]
        assert ctx["label"] == "channel event"
        assert ctx["data"]["reply"]["channel"] == channel
    settings = [params for method, params in peer.calls if method == "set_settings"]
    assert settings and all(p["approval_mode"] == "allow" for p in settings)
    assert not any(method in ("approve", "deny") for method, _ in peer.calls)


# --- Prompt provisioning and MCP tool schema/description contracts -----------


def test_provisioned_agents_md_declares_s2_capture_contract_and_keeps_channels():
    """Provisioned AGENTS.md declares the S2 capture contract without adding
    a host setting or altering # Channels rules."""
    rendered = provision.settings(8107)
    assert set(rendered) == {"settings.toml", "nm_mcp_server", "AGENTS.md"}
    rules = rendered["AGENTS.md"]

    delegate_block = rules.split("Delegate by default:\n", 1)[1].split("\nTools:", 1)[0]
    assert "structured record update" in delegate_block.lower()
    tools_block = rules.split("Tools:\n", 1)[1].split("\nSafety:", 1)[0]
    assert "people, commitments" in tools_block.lower()

    personal = (
        rules.split("People and commitments:\n", 1)[1]
        .split("\n# Channels", 1)[0]
        .lower()
    )
    for clause in (
        "web and imessage turns",
        "not any capitalized token",
        "never infer",
        "message from the operator to you is never contact with another person",
        "ambiguous_target",
        "write nothing yet",
        "one short disambiguation question",
        "one atomic",
        "never pass server-owned provenance",
        "never copy raw source text",
        "expected_version",
        "read_after",
        "read back the current record",
        "separate retention",
        "never claim cross-store erasure",
        "never delegate record crud",
        "delegate substantial",
    ):
        assert clause in personal

    channels_block = rules.split("# Channels\n", 1)[1].split("\n# Relay", 1)[0]
    for marker in (
        '## web (`reply.channel` = "web")',
        '## iMessage (`reply.channel` = "imessage")',
        "Answer a text with `message(text)`.",
        "Ask at most one question per text.",
    ):
        assert marker in channels_block

    assert "personal_reminder" not in rules


def test_mcp_personal_tool_counts_schemas_and_descriptions_match_s2_contract():
    """MCP tools/list keeps S1 action counts and nm_describe exposes the S2
    closed schemas, CAS rules, direction semantics, ambiguity, and retention text."""
    pm.initialize()
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    headers = tools.begin_main("s2-schema", None)[0]["headers"]
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)

    server_owned_or_forbidden = {
        "source_channel",
        "source_event_id",
        "last_contact_source",
        "relationship_category",
        "raw_text",
        "transcript",
        "phone",
        "email",
    }

    with TestClient(app, headers=headers) as client:
        listed = client.post(
            MCP_PATH, json={"id": 1, "jsonrpc": "2.0", "method": "tools/list"}
        )
        assert listed.status_code == 200, listed.text
        by_name = {
            entry["name"]: entry["inputSchema"]["properties"]
            for entry in listed.json()["result"]["tools"]
        }
        reads = by_name[NM_QUERY]["resource"]["enum"]
        writes = by_name[NM_WRITE]["action"]["enum"]
        assert len(reads) == 28 and len(writes) == 24
        assert set(personal_tools.QUERIES) <= set(reads)
        assert set(personal_tools.ACTIONS) <= set(writes)
        assert len(personal_tools.QUERIES) == 4 and len(personal_tools.ACTIONS) == 7

        described: dict[str, dict] = {}
        for name in (*personal_tools.QUERIES, *personal_tools.ACTIONS):
            desc = _mcp_post(client, NM_DESCRIBE, {"name": name})
            described[name] = desc
            schema = desc["params_schema"]
            assert schema["additionalProperties"] is False
            assert not (server_owned_or_forbidden & set(schema["properties"]))

        for name in (
            "person.update",
            "person.delete",
            "commitment.update",
            "commitment.complete",
            "commitment.delete",
        ):
            schema = described[name]["params_schema"]
            assert "expected_version" in schema["required"]
            assert "expected_version" in described[name]["description"]
            assert "read_after" in described[name]["description"]
            assert "conflict" in described[name]["description"]

        for name in ("person.create", "commitment.create"):
            schema = described[name]["params_schema"]
            assert "expected_version" not in schema["properties"]
            assert "read_after" in described[name]["description"]

        for name in ("commitment.list", "commitment.create", "commitment.update"):
            direction = described[name]["params_schema"]["properties"]["direction"]
            assert direction["enum"] == ["operator_to_person", "person_to_operator"]
            assert "operator_to_person" in direction["description"]
            assert "person_to_operator" in direction["description"]
        assert "operator_to_person" in described["commitment.create"]["description"]
        assert "person_to_operator" in described["commitment.create"]["description"]

        for name in ("person.get", "commitment.list", "commitment.create"):
            assert "ambiguous_target" in described[name]["description"]
        for name in (
            "person.create",
            "person.update",
            "commitment.create",
            "commitment.update",
        ):
            text = described[name]["description"].lower()
            assert "raw source text" in text
            assert "never infer" in text
        for name in ("person.delete", "commitment.delete"):
            text = described[name]["description"].lower()
            assert "retained_stores" in text
            assert "retention_note" in text
            assert "separate retention" in text

        person_props = described["person.create"]["params_schema"]["properties"]
        assert "agent" in person_props["last_contact_at"]["description"].lower()
        assert "never infer" in person_props["birthday_year"]["description"].lower()
        assert (
            "never infer"
            in person_props["contact_interval_days"]["description"].lower()
        )
        cmt_props = described["commitment.create"]["params_schema"]["properties"]
        assert "review_on" in cmt_props["due_at"]["description"]


# --- Deterministic host runtime and channel egress contracts -----------------


@pytest.mark.parametrize("channel", CHANNELS)
def test_web_and_imessage_runner_turns_share_personal_write_authority_and_provenance(
    tmp_path, channel
):
    """During an active web or iMessage MainThreadRunner turn, direct MCP
    personal writes execute without approvals, stamp server-owned channel/event
    provenance, and emit content-free audit rows."""

    async def check(peer, path):
        async with _active_channel_turn(peer, path, channel) as (
            _main,
            item,
            runner,
            task,
            tools,
            published,
        ):
            created = await _mcp_write(
                tools,
                "person.create",
                {
                    "display_name": "Alex Example",
                    "last_contact_at": "2026-12-20T18:00:00Z",
                },
            )
            assert created["ok"] is True
            person = created["receipt"]
            assert person["last_contact_source"] == channel
            assert person["version"] == 1

            cmt_res = await _mcp_write(
                tools,
                "commitment.create",
                {
                    "person_id": person["id"],
                    "direction": "operator_to_person",
                    "summary": "Send the revised draft",
                },
            )
            assert cmt_res["ok"] is True
            cmt = cmt_res["receipt"]
            assert cmt["source_channel"] == channel
            assert cmt["source_event_id"] == item.id

            await finish(peer, runner, task)

        assert peer.decisions == [] and "approval" not in published
        _assert_channel_send_envelope(peer, channel)
        audit_blob = json.dumps(
            rows("SELECT type,tool,summary,result FROM audit_events")
        )
        for sentinel in ("Alex Example", "revised draft"):
            assert sentinel not in audit_blob

    run_peer(tmp_path, check, HeldPeer)


def test_mcp_personal_host_guardrails_block_ambiguity_forged_provenance_and_disclose_retention():
    """MCP host layer enforces fail-closed ambiguity, rejects forged provenance
    and unsupported inferred/direction fields without mutating state, reports
    person.update CAS conflicts with read_after, and returns retention disclosures
    on both commitment.delete and person.delete."""

    async def check():
        main, service, http_client, _ = await mounted()
        pm.initialize()
        runner = runner_for_writes(service)
        tools = Tools({m.name: m for m in discover(REPO_ROOT)})
        auth = tools.begin_main(main.conversation_id, runner._mutate)[0]["headers"]
        mcp_app = FastAPI()
        mcp_app.post(MCP_PATH)(tools.endpoint)
        event = await main.enqueue(inbound("mcp host contract", channel="web"))
        await running(main, event.id)

        try:
            with TestClient(mcp_app, headers=auth) as client:
                first = _mcp_post(
                    client,
                    NM_WRITE,
                    {
                        "action": "person.create",
                        "params": {
                            "display_name": "Alex Example",
                            "aliases": ["Alex"],
                        },
                    },
                )["receipt"]
                second = _mcp_post(
                    client,
                    NM_WRITE,
                    {
                        "action": "person.create",
                        "params": {
                            "display_name": "Alex Sample",
                            "aliases": ["Alex"],
                        },
                    },
                )["receipt"]

                # Ambiguous lookup/write fails closed over MCP without leaking
                # candidates or writing a commitment row; person.list exposes
                # candidates for disambiguation.
                before_commitments = rows("SELECT id FROM commitments ORDER BY id")

                ambiguous_get = _mcp_post(
                    client,
                    NM_QUERY,
                    {"resource": "person.get", "params": {"name": "Alex"}},
                )
                assert ambiguous_get["error"]["code"] == "ambiguous_target"
                assert "Example" not in json.dumps(ambiguous_get)
                assert "Sample" not in json.dumps(ambiguous_get)

                ambiguous_list = _mcp_post(
                    client,
                    NM_QUERY,
                    {"resource": "commitment.list", "params": {"person_name": "Alex"}},
                )
                assert ambiguous_list["error"]["code"] == "ambiguous_target"

                ambiguous_write = _mcp_post(
                    client,
                    NM_WRITE,
                    {
                        "action": "commitment.create",
                        "params": {
                            "person_name": "Alex",
                            "direction": "operator_to_person",
                            "summary": "Send notes",
                        },
                    },
                )
                assert ambiguous_write["error"]["code"] == "ambiguous_target"
                assert (
                    rows("SELECT id FROM commitments ORDER BY id") == before_commitments
                )
                audit_after_ambiguous = json.dumps(
                    rows("SELECT type,tool,summary,result FROM audit_events")
                )
                for sentinel in ("Alex", "Example", "Sample", "Send notes"):
                    assert sentinel not in audit_after_ambiguous

                candidates = _mcp_post(
                    client,
                    NM_QUERY,
                    {"resource": "person.list", "params": {"q": "Alex"}},
                )
                assert {p["display_name"] for p in candidates["people"]} == {
                    "Alex Example",
                    "Alex Sample",
                }

                # Forged server-owned provenance, unsupported inferred fields, and invalid
                # direction are rejected at MCP validation with zero DB/audit mutation.
                before_people = rows("SELECT * FROM people ORDER BY id")
                before_audit = rows("SELECT * FROM audit_events ORDER BY rowid")
                rejected_cases = [
                    (
                        "person.create",
                        {
                            "display_name": "Casey Sample",
                            "relationship_category": "friend",
                        },
                        "friend",
                    ),
                    (
                        "commitment.create",
                        {
                            "person_id": first["id"],
                            "direction": "operator_to_person",
                            "summary": "Send draft",
                            "source_channel": "email",
                            "source_event_id": "forged",
                        },
                        "forged",
                    ),
                    (
                        "person.update",
                        {
                            "id": first["id"],
                            "expected_version": 1,
                            "last_contact_at": "2026-12-21T10:00:00Z",
                            "last_contact_source": "email",
                        },
                        "email",
                    ),
                    (
                        "commitment.create",
                        {
                            "person_id": first["id"],
                            "direction": "unclear",
                            "summary": "Follow up",
                        },
                        "unclear",
                    ),
                ]
                for action, params, sentinel in rejected_cases:
                    res = _mcp_post(
                        client, NM_WRITE, {"action": action, "params": params}
                    )
                    assert res["error"]["code"] == "invalid_params", (action, res)
                    assert sentinel not in json.dumps(res)

                assert rows("SELECT * FROM people ORDER BY id") == before_people
                assert (
                    rows("SELECT id FROM commitments ORDER BY id") == before_commitments
                )
                assert rows("SELECT * FROM audit_events ORDER BY rowid") == before_audit

                # person.update CAS conflict over MCP returns read_after=person.get.
                updated = _mcp_post(
                    client,
                    NM_WRITE,
                    {
                        "action": "person.update",
                        "params": {
                            "id": first["id"],
                            "expected_version": 1,
                            "birthday_month": 5,
                            "birthday_day": 19,
                        },
                    },
                )
                assert updated["ok"] is True
                assert updated["receipt"]["version"] == 2
                assert updated["receipt"]["read_after"] == "person.get"

                stale = _mcp_post(
                    client,
                    NM_WRITE,
                    {
                        "action": "person.update",
                        "params": {
                            "id": first["id"],
                            "expected_version": 1,
                            "contact_interval_days": 30,
                        },
                    },
                )
                assert stale["error"]["code"] == "conflict"
                assert stale["error"]["read_after"] == "person.get"
                assert "person.get" in stale["error"]["hint"]

                # Standalone commitment.delete and person.delete both return the full
                # retained_stores disclosure and separate-retention note over MCP.
                cmt = _mcp_post(
                    client,
                    NM_WRITE,
                    {
                        "action": "commitment.create",
                        "params": {
                            "person_id": second["id"],
                            "direction": "person_to_operator",
                            "summary": "Share summary",
                        },
                    },
                )["receipt"]
                assert cmt["due_at"] is None and cmt["review_on"] is not None

                c_deleted = _mcp_post(
                    client,
                    NM_WRITE,
                    {
                        "action": "commitment.delete",
                        "params": {"id": cmt["id"], "expected_version": 1},
                    },
                )
                assert c_deleted["ok"] is True
                assert c_deleted["receipt"]["deleted"] is True
                assert set(c_deleted["receipt"]["retained_stores"]) == set(
                    pm.RETAINED_STORES
                )
                assert "separate retention" in c_deleted["receipt"]["retention_note"]

                p_deleted = _mcp_post(
                    client,
                    NM_WRITE,
                    {
                        "action": "person.delete",
                        "params": {"id": first["id"], "expected_version": 2},
                    },
                )
                assert p_deleted["ok"] is True
                assert set(p_deleted["receipt"]["retained_stores"]) == set(
                    pm.RETAINED_STORES
                )
                assert "separate retention" in p_deleted["receipt"]["retention_note"]
        finally:
            await http_client.aclose()

    asyncio.run(within(check()))


def test_imessage_personal_writes_require_explicit_message_and_keep_silent_turn_notice(
    monkeypatch,
):
    """Host iMessage egress contract: directly invoked personal_tools writes
    never auto-text, explicit message() remains the only phone egress, and a
    text turn with personal writes but no message() still queues notice:<event_id>."""
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def check():
        clock = Clock()
        main, service, adapter, linq, _ = await setup(clock=clock)
        pm.initialize()

        # Turn 1: direct personal_tools writes + explicit message() -> only message() texts.
        clock.advance(minutes=1)
        linq.inbound(1, "inbound turn 1", at=clock())
        await adapter.poll()
        ev1 = rows("SELECT id FROM main_thread_events ORDER BY seq")[-1]["id"]
        await running(main, ev1)

        person_w = personal_tools.ACTIONS["person.create"].prepare(
            {
                "display_name": "Taylor Sample",
                "last_contact_at": "2026-12-21T12:00:00Z",
            }
        )
        person = await runner_for_writes(service)._mutate(person_w, ["h"])
        assert person["last_contact_source"] == "imessage"

        cmt_w = personal_tools.ACTIONS["commitment.create"].prepare(
            {
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "Send the draft",
            }
        )
        cmt = await runner_for_writes(service)._mutate(cmt_w, ["h"])
        assert cmt["source_channel"] == "imessage"
        assert cmt["source_event_id"] == ev1

        msg = await runner_for_writes(service)._mutate(
            message_tool.prepare({"text": "noted."}),
            ["h"],
        )
        steps1 = (
            Call(
                0,
                "pm-1",
                "nm__nm_write",
                {
                    "action": "person.create",
                    "params": {"display_name": "Taylor Sample"},
                },
                False,
                "done",
                {"content": json.dumps({"ok": True, "receipt": person})},
            ),
            Call(
                0,
                "pm-2",
                "nm__nm_write",
                {"action": "commitment.create", "params": {"person_id": person["id"]}},
                False,
                "done",
                {"content": json.dumps({"ok": True, "receipt": cmt})},
            ),
            Call(
                0,
                "msg-1",
                "nm__message",
                {"text": "noted."},
                False,
                "done",
                {"content": json.dumps({"ok": True, "receipt": msg})},
            ),
        )
        await project(main, ev1, (("r1", "web-only assistant reply"),), steps1)
        await drain(adapter, clock)
        assert linq.texts() == ["noted."]
        assert rows("SELECT * FROM main_thread_events WHERE channel='host'") == []

        # Turn 2: direct commitment.complete WITHOUT message() -> no phone send, notice queued.
        clock.advance(minutes=1)
        linq.inbound(2, "inbound turn 2", at=clock())
        await adapter.poll()
        ev2 = rows("SELECT id FROM main_thread_events ORDER BY seq")[-1]["id"]
        await running(main, ev2)

        done_w = personal_tools.ACTIONS["commitment.complete"].prepare(
            {"id": cmt["id"], "expected_version": 1}
        )
        done = await runner_for_writes(service)._mutate(done_w, ["h"])
        assert done["status"] == "completed"

        steps2 = (
            Call(
                0,
                "pm-3",
                "nm__nm_write",
                {"action": "commitment.complete", "params": {"id": cmt["id"]}},
                False,
                "done",
                {"content": json.dumps({"ok": True, "receipt": done})},
            ),
        )
        delivery2 = rows(
            "SELECT delivery_id FROM main_thread_events WHERE id=?", (ev2,)
        )[0]["delivery_id"]
        turn2 = ReplayTurn(
            f"t-{ev2}",
            "completed",
            delivery2,
            (("r2", "web-only reply without message"),),
            steps=steps2,
        )
        await main.project("root", f"t-{ev1}", [turn2], turn2.id)
        await drain(adapter, clock)
        assert linq.texts() == ["noted."]
        assert rows(
            "SELECT external_message_id, state FROM main_thread_events WHERE channel='host'"
        ) == [{"external_message_id": f"notice:{ev2}", "state": "queued"}]

    asyncio.run(within(check()))
