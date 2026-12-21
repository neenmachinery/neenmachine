"""NM-267 S2: explicit capture contract, tool schemas, and web/iMessage channel journeys."""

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
from test_native_agent_main_authority import CHANNELS, HeldPeer, call_mcp, finish, start
from test_native_agent_main_runner import run_peer
from test_native_agent_main_thread import rows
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


def _tool_rows(calls: list[tuple[str, str, dict, dict]]) -> list[dict]:
    """Build zeta assistant tool_use + tool_result rows for transcript projection."""
    items: list[dict] = []
    for call_id, name, arguments, output in calls:
        tool_call = {"id": call_id, "name": name, "arguments": arguments}
        items.append(
            {
                "id": f"use-{call_id}",
                "role": "assistant",
                "content": [{"type": "tool_use", "tool_call": tool_call}],
                "tool_result": None,
            }
        )
        items.append(
            {
                "id": f"res-{call_id}",
                "role": "tool_result",
                "content": [],
                "tool_result": {
                    "tool_call_id": call_id,
                    "content": json.dumps(output),
                    "is_error": isinstance(output, dict) and "error" in output,
                },
            }
        )
    return items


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


async def _mcp_query(tools: Tools, resource: str, params: dict) -> dict:
    return await call_mcp(
        tools,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": NM_QUERY,
                "arguments": {"resource": resource, "params": params},
            },
        },
    )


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


# --- Tool descriptions, schemas, and provisioning contract --------------------


def test_mcp_personal_tool_schemas_and_descriptions_match_s2_contract():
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
        described: dict[str, dict] = {}
        for name in (*personal_tools.QUERIES, *personal_tools.ACTIONS):
            desc = _mcp_post(client, NM_DESCRIBE, {"name": name})
            described[name] = desc
            schema = desc["params_schema"]
            assert schema["additionalProperties"] is False
            assert not (server_owned_or_forbidden & set(schema["properties"]))

        # Exact CAS requirements: expected_version required on update/complete/delete,
        # absent on create.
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

        # Explicit direction semantics on commitment tools.
        for name in ("commitment.list", "commitment.create", "commitment.update"):
            direction = described[name]["params_schema"]["properties"]["direction"]
            assert direction["enum"] == ["operator_to_person", "person_to_operator"]
            assert "operator_to_person" in direction["description"]
            assert "person_to_operator" in direction["description"]
        assert "operator_to_person" in described["commitment.create"]["description"]
        assert "person_to_operator" in described["commitment.create"]["description"]

        # Ambiguity, privacy, and deletion disclosure contracts.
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

        # Person contact timestamp explicitly separates messages to the agent from
        # contact with another person, and birthday year is never inferred.
        person_props = described["person.create"]["params_schema"]["properties"]
        assert "agent" in person_props["last_contact_at"]["description"].lower()
        assert "never infer" in person_props["birthday_year"]["description"].lower()
        assert (
            "never infer"
            in person_props["contact_interval_days"]["description"].lower()
        )
        # Undated commitment schema teaches review_on default instead of fabricating due_at.
        cmt_props = described["commitment.create"]["params_schema"]["properties"]
        assert "review_on" in cmt_props["due_at"]["description"]

    # Provisioned AGENTS.md keeps existing channel rules intact and adds no host flag.
    rendered = provision.settings(8107)
    assert set(rendered) == {"settings.toml", "nm_mcp_server", "AGENTS.md"}
    rules = rendered["AGENTS.md"]
    assert "# Channels\n" in rules
    channels_block = rules.split("# Channels\n", 1)[1].split("\n# Relay", 1)[0]
    for marker in (
        '## web (`reply.channel` = "web")',
        '## iMessage (`reply.channel` = "imessage")',
        "Answer a text with `message(text)`.",
        "Ask at most one question per text.",
    ):
        assert marker in channels_block


# --- End-to-end web & iMessage capture journeys -------------------------------


@pytest.mark.parametrize("channel", CHANNELS)
def test_channel_capture_journey_same_authority_provenance_and_no_approval(
    tmp_path, channel
):
    """Covers explicit person, atomic fields, birthday month/day (no year),
    explicit reported contact, both promise directions, ambiguous match with
    no write, correction + CAS + read-back, completion, and forget disclosure
    on both web and iMessage with identical authority and server-owned provenance."""

    async def check(peer, path):
        async with _active_channel_turn(peer, path, channel) as (
            _main,
            item,
            runner,
            task,
            tools,
            published,
        ):
            # 1. Explicit person + birthday (month/day only, no inferred year) +
            #    explicit reported contact in ONE atomic create call.
            created = await _mcp_write(
                tools,
                "person.create",
                {
                    "display_name": "Alex Example",
                    "aliases": ["Alex"],
                    "birthday_month": 4,
                    "birthday_day": 12,
                    "last_contact_at": "2026-12-20T18:00:00Z",
                },
            )
            assert created["ok"] is True
            person = created["receipt"]
            assert person["display_name"] == "Alex Example"
            assert person["birthday_month"] == 4
            assert person["birthday_day"] == 12
            assert person["birthday_year"] is None
            assert person["last_contact_at"] == "2026-12-20T18:00:00.000+00:00"
            assert person["last_contact_source"] == channel
            assert person["contact_interval_days"] is None
            assert person["version"] == 1
            assert person["read_after"] == "person.list"

            # 2. Both promise directions with server-owned channel + event provenance.
            #    operator_to_person with explicit due_at:
            out_res = await _mcp_write(
                tools,
                "commitment.create",
                {
                    "person_id": person["id"],
                    "direction": "operator_to_person",
                    "summary": "Send the revised draft",
                    "due_at": "2026-12-26T17:00:00Z",
                },
            )
            assert out_res["ok"] is True
            c_out = out_res["receipt"]
            assert c_out["direction"] == "operator_to_person"
            assert c_out["due_at"] == "2026-12-26T17:00:00.000+00:00"
            assert c_out["review_on"] is None
            assert c_out["source_channel"] == channel
            assert c_out["source_event_id"] == item.id

            #    person_to_operator without due_at -> deterministic review_on, no fabricated due_at:
            in_res = await _mcp_write(
                tools,
                "commitment.create",
                {
                    "person_id": person["id"],
                    "direction": "person_to_operator",
                    "summary": "Share the updated invoice",
                },
            )
            assert in_res["ok"] is True
            c_in = in_res["receipt"]
            assert c_in["direction"] == "person_to_operator"
            assert c_in["due_at"] is None
            assert c_in["review_on"] is not None
            assert c_in["source_channel"] == channel
            assert c_in["source_event_id"] == item.id

            #    Unclear/invalid direction fails closed without writing or auditing.
            unclear = await _mcp_write(
                tools,
                "commitment.create",
                {
                    "person_id": person["id"],
                    "direction": "unclear",
                    "summary": "Follow up",
                },
            )
            assert unclear["error"]["code"] == "invalid_params"

            # 3. Ambiguous person match blocks writes and returns candidate list for
            #    one disambiguation question.
            other = await _mcp_write(
                tools,
                "person.create",
                {"display_name": "Alex Sample", "aliases": ["Alex"]},
            )
            assert other["ok"] is True
            ambiguous_read = await _mcp_query(tools, "person.get", {"name": "Alex"})
            assert ambiguous_read["error"]["code"] == "ambiguous_target"
            assert "Example" not in json.dumps(ambiguous_read)
            assert "Sample" not in json.dumps(ambiguous_read)

            before_commitments = rows("SELECT id FROM commitments ORDER BY id")
            ambiguous_write = await _mcp_write(
                tools,
                "commitment.create",
                {
                    "person_name": "Alex",
                    "direction": "operator_to_person",
                    "summary": "Send notes",
                },
            )
            assert ambiguous_write["error"]["code"] == "ambiguous_target"
            assert rows("SELECT id FROM commitments ORDER BY id") == before_commitments

            candidates = await _mcp_query(tools, "person.list", {"q": "Alex"})
            assert {p["display_name"] for p in candidates["people"]} == {
                "Alex Example",
                "Alex Sample",
            }

            # 4. Correction + CAS conflict + read-back of changed field.
            updated = await _mcp_write(
                tools,
                "person.update",
                {
                    "id": person["id"],
                    "expected_version": 1,
                    "birthday_month": 5,
                    "birthday_day": 19,
                },
            )
            assert updated["ok"] is True
            assert updated["receipt"]["version"] == 2
            assert updated["receipt"]["read_after"] == "person.get"

            stale = await _mcp_write(
                tools,
                "person.update",
                {
                    "id": person["id"],
                    "expected_version": 1,
                    "contact_interval_days": 30,
                },
            )
            assert stale["error"]["code"] == "conflict"
            assert stale["error"]["read_after"] == "person.get"
            assert "person.get" in stale["error"]["hint"]

            read_back = await _mcp_query(tools, "person.get", {"id": person["id"]})
            assert (
                read_back["birthday_month"],
                read_back["birthday_day"],
                read_back["birthday_year"],
                read_back["version"],
            ) == (5, 19, None, 2)

            # 5. Completion via commitment.complete at expected_version.
            completed = await _mcp_write(
                tools,
                "commitment.complete",
                {"id": c_out["id"], "expected_version": 1},
            )
            assert completed["ok"] is True
            assert completed["receipt"]["status"] == "completed"
            assert completed["receipt"]["completed_at"] is not None
            active_remaining = await _mcp_query(
                tools, "commitment.list", {"person_id": person["id"]}
            )
            assert [c["id"] for c in active_remaining["commitments"]] == [c_in["id"]]

            # 6. Forget / delete disclosure for both commitment.delete and person.delete.
            #    Delete one standalone commitment on the second person first.
            c_del_create = await _mcp_write(
                tools,
                "commitment.create",
                {
                    "person_id": other["receipt"]["id"],
                    "direction": "operator_to_person",
                    "summary": "Send summary",
                },
            )
            assert c_del_create["ok"] is True
            c_deleted = await _mcp_write(
                tools,
                "commitment.delete",
                {"id": c_del_create["receipt"]["id"], "expected_version": 1},
            )
            assert c_deleted["ok"] is True
            assert c_deleted["receipt"]["deleted"] is True
            assert set(c_deleted["receipt"]["retained_stores"]) == set(
                pm.RETAINED_STORES
            )
            assert "separate retention" in c_deleted["receipt"]["retention_note"]

            #    Delete person cascades its remaining commitments and discloses retention.
            p_deleted = await _mcp_write(
                tools,
                "person.delete",
                {"id": person["id"], "expected_version": 2},
            )
            assert p_deleted["ok"] is True
            assert p_deleted["receipt"]["deleted"] is True
            assert p_deleted["receipt"]["deleted_commitments"] == 2
            assert set(p_deleted["receipt"]["retained_stores"]) == set(
                pm.RETAINED_STORES
            )
            assert "separate retention" in p_deleted["receipt"]["retention_note"]

            await finish(peer, runner, task)

        assert peer.decisions == [] and "approval" not in published
        _assert_channel_send_envelope(peer, channel)
        audit_blob = json.dumps(
            rows("SELECT type,tool,summary,result FROM audit_events")
        )
        for sentinel in ("Alex Example", "Alex Sample", "revised draft", "invoice"):
            assert sentinel not in audit_blob

    run_peer(tmp_path, check, HeldPeer)


@pytest.mark.parametrize("channel", CHANNELS)
def test_inbound_message_to_agent_does_not_update_other_persons_last_contact(
    tmp_path, channel
):
    """An ordinary web or iMessage turn to the agent never automatically creates
    a person or updates another person's last_contact_at."""

    async def check(peer, path):
        pm.initialize()
        seeded = pm.change(
            {
                "op": "person.create",
                "display_name": "Morgan Example",
                "last_contact_at": "2026-12-10T12:00:00Z",
            },
            source_channel="operator",
        )
        before_people = rows("SELECT * FROM people ORDER BY id")

        async with _active_channel_turn(peer, path, channel) as (
            _main,
            _item,
            runner,
            task,
            _tools,
            _published,
        ):
            before_audit = rows("SELECT * FROM audit_events ORDER BY rowid")
            await finish(peer, runner, task)

        _assert_channel_send_envelope(peer, channel)
        after = pm.query({"op": "person.get", "id": seeded["id"]})
        assert after["last_contact_at"] == "2026-12-10T12:00:00.000+00:00"
        assert after["last_contact_source"] == "operator"
        assert after["version"] == 1
        assert rows("SELECT * FROM people ORDER BY id") == before_people
        assert rows("SELECT * FROM audit_events ORDER BY rowid") == before_audit == []

    run_peer(tmp_path, check, HeldPeer)


@pytest.mark.parametrize("channel", CHANNELS)
def test_both_channels_reject_raw_source_and_sensitive_values_without_mutation(
    tmp_path, channel
):
    """Raw source text, sensitive third-party facts, and forged/inferred fields
    are rejected on both web and iMessage without mutating state or leaking values."""

    async def check(peer, path):
        async with _active_channel_turn(peer, path, channel) as (
            _main,
            _item,
            runner,
            task,
            tools,
            _published,
        ):
            person_res = await _mcp_write(
                tools, "person.create", {"display_name": "Jordan Sample"}
            )
            assert person_res["ok"] is True
            person_id = person_res["receipt"]["id"]
            before_people = rows("SELECT * FROM people ORDER BY id")
            before_commitments = rows("SELECT * FROM commitments ORDER BY id")
            before_audit = rows("SELECT * FROM audit_events ORDER BY rowid")

            rejected_cases = [
                (
                    "commitment.create",
                    {
                        "person_id": person_id,
                        "direction": "operator_to_person",
                        "summary": '[in reply to your message: "send the draft"]',
                    },
                    "prohibited_content",
                    "send the draft",
                ),
                (
                    "commitment.create",
                    {
                        "person_id": person_id,
                        "direction": "person_to_operator",
                        "summary": '"I will send it Friday"',
                    },
                    "prohibited_content",
                    "send it Friday",
                ),
                (
                    "commitment.create",
                    {
                        "person_id": person_id,
                        "direction": "operator_to_person",
                        "summary": "Call +1-000-010-0199 tomorrow",
                    },
                    "prohibited_content",
                    "010-0199",
                ),
                (
                    "commitment.create",
                    {
                        "person_id": person_id,
                        "direction": "operator_to_person",
                        "summary": "Diagnosis: asthma follow-up",
                    },
                    "prohibited_content",
                    "asthma",
                ),
                (
                    "person.create",
                    {
                        "display_name": "Casey Sample",
                        "relationship_category": "friend",
                    },
                    "invalid_params",
                    "friend",
                ),
                (
                    "commitment.create",
                    {
                        "person_id": person_id,
                        "direction": "operator_to_person",
                        "summary": "Send draft",
                        "source_channel": "email",
                        "source_event_id": "forged",
                    },
                    "invalid_params",
                    "forged",
                ),
                (
                    "person.update",
                    {
                        "id": person_id,
                        "expected_version": 1,
                        "last_contact_at": "2026-12-21T10:00:00Z",
                        "last_contact_source": "email",
                    },
                    "invalid_params",
                    "email",
                ),
            ]
            for action, params, expected_code, sentinel in rejected_cases:
                res = await _mcp_write(tools, action, params)
                assert res["error"]["code"] == expected_code, (action, params, res)
                assert sentinel not in json.dumps(res)

            assert rows("SELECT * FROM people ORDER BY id") == before_people
            assert rows("SELECT * FROM commitments ORDER BY id") == before_commitments
            assert rows("SELECT * FROM audit_events ORDER BY rowid") == before_audit
            await finish(peer, runner, task)

    run_peer(tmp_path, check, HeldPeer)


def test_imessage_personal_writes_still_require_explicit_message_and_keep_notice(
    monkeypatch,
):
    """Personal-manager writes during an iMessage turn never auto-text: phone
    output still requires explicit message(), and omitting message() still
    enqueues the normal host notice."""
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def check():
        clock = Clock()
        main, service, adapter, linq, _ = await setup(clock=clock)
        pm.initialize()

        # Turn 1: explicit person + promise saved AND agent calls message().
        clock.advance(minutes=1)
        linq.inbound(
            1, "i spoke with Taylor today and promised to send the draft", at=clock()
        )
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
            message_tool.prepare(
                {"text": "noted your promise to send the draft to taylor."}
            ),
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
                {"text": "noted your promise to send the draft to taylor."},
                False,
                "done",
                {"content": json.dumps({"ok": True, "receipt": msg})},
            ),
        )
        await project(main, ev1, (("r1", "web-only assistant reply"),), steps1)
        await drain(adapter, clock)
        assert linq.texts() == ["noted your promise to send the draft to taylor."]
        assert rows("SELECT * FROM main_thread_events WHERE channel='host'") == []

        # Turn 2: completion saved WITHOUT message() -> nothing texted, notice queued.
        clock.advance(minutes=1)
        linq.inbound(2, "done with taylor's draft", at=clock())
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
            (("r2", "marked done on web only"),),
            steps=steps2,
        )
        await main.project("root", f"t-{ev1}", [turn2], turn2.id)
        await drain(adapter, clock)
        assert linq.texts() == ["noted your promise to send the draft to taylor."]
        assert rows(
            "SELECT external_message_id, state FROM main_thread_events WHERE channel='host'"
        ) == [{"external_message_id": f"notice:{ev2}", "state": "queued"}]

    asyncio.run(within(check()))


@pytest.mark.parametrize("channel", CHANNELS)
def test_in_turn_crud_and_delegated_followup_boundary(tmp_path, channel):
    """Record CRUD runs directly in the main turn on both channels without
    delegation or approval, while substantial follow-on work uses delegation."""

    async def check(peer, path):
        async with _active_channel_turn(peer, path, channel) as (
            _main,
            item,
            runner,
            task,
            tools,
            published,
        ):
            person_res = await _mcp_write(
                tools,
                "person.create",
                {"display_name": "Riley Sample"},
            )
            assert person_res["ok"] is True
            cmt_res = await _mcp_write(
                tools,
                "commitment.create",
                {
                    "person_id": person_res["receipt"]["id"],
                    "direction": "operator_to_person",
                    "summary": "Prepare research brief for discussion",
                },
            )
            assert cmt_res["ok"] is True
            assert cmt_res["receipt"]["source_channel"] == channel
            assert cmt_res["receipt"]["source_event_id"] == item.id

            # Project one turn where short CRUD ran in-turn via nm__nm_write and
            # substantial follow-on research was delegated to a child agent.
            turn_tools = _tool_rows(
                [
                    (
                        "call-crud",
                        "nm__nm_write",
                        {
                            "action": "commitment.create",
                            "params": {
                                "person_id": person_res["receipt"]["id"],
                                "direction": "operator_to_person",
                                "summary": "Prepare research brief for discussion",
                            },
                        },
                        cmt_res,
                    ),
                    (
                        "call-delegate",
                        "delegate",
                        {"task": "Research background topic for brief"},
                        {"ok": True, "summary": "Research summary ready"},
                    ),
                ]
            )
            await finish(peer, runner, task, *turn_tools)

        assert peer.decisions == [] and "approval" not in published
        _assert_channel_send_envelope(peer, channel)
        tool_rows = [
            json.loads(r["tool"])
            for r in rows("SELECT tool FROM messages WHERE role='tool' ORDER BY rowid")
        ]
        assert [(t["name"], t["status"]) for t in tool_rows] == [
            ("nm__nm_write", "done"),
            ("delegate", "done"),
        ]
        # Provisioned prompt enforces the same boundary for both channels.
        personal_rules = (
            provision.settings(8107)["AGENTS.md"]
            .split("People and commitments:\n", 1)[1]
            .split("\n# Channels", 1)[0]
            .lower()
        )
        assert "never delegate record crud" in personal_rules
        assert "delegate substantial" in personal_rules

    run_peer(tmp_path, check, HeldPeer)
