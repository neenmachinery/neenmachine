"""NM-267 S1: structured personal manager store, MCP tools, HTTP routes, audit, and migration."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nm_core.db import DatabaseBusy, connect, transaction
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT
from nm_svc_agent import automations, personal_tools, watchers
from nm_svc_agent import personal_manager as pm
from nm_svc_agent.app import app as agent_app
from nm_svc_agent.main_thread import MainThread
from nm_svc_agent.tools import MCP_PATH, NM_DESCRIBE, NM_QUERY, NM_WRITE, Tools
from test_native_agent_main_api import mounted, within
from test_native_agent_main_authority import exercise_legacy
from test_native_agent_main_thread import inbound, rows
from test_native_agent_media import runner_for_writes, running

NOW = datetime(2026, 12, 21, 15, 30, 0, tzinfo=UTC)
SENTINEL_PERSON = "SYNTH-PERSON-ALPHA-9173"
SENTINEL_ALIAS = "SYNTH-ALIAS-BRAVO-4418"
SENTINEL_SUMMARY = "SYNTH-COMMITMENT-DELTA-8824"


@pytest.fixture
def store():
    asyncio.run(MainThread.open())
    pm.initialize()


def _mcp_call(client: TestClient, tool: str, arguments: dict) -> dict:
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


# --- Core store: schema, CRUD, CAS, snooze, cascade, leap-day -----------------


def test_schema_is_additive_and_identity_ready_table_is_empty(store):
    # Re-running initialize is idempotent.
    pm.initialize()
    tables = {
        row["name"] for row in rows("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"people", "commitments", "contact_identities"} <= tables
    assert rows("SELECT * FROM contact_identities") == []


def test_person_and_commitment_lifecycle_directions_cas_snooze_and_cascade(store):
    p1 = pm.change(
        {
            "op": "person.create",
            "display_name": f"  {SENTINEL_PERSON}  ",
            "aliases": [SENTINEL_ALIAS, SENTINEL_ALIAS.lower(), "Colleague"],
            "birthday_month": 4,
            "birthday_day": 12,
            "birthday_year": 1990,
            "last_contact_at": "2026-12-20T10:00:00-05:00",
            "contact_interval_days": 42,
        },
        source_channel="imessage",
        now=NOW,
    )
    assert p1["id"].startswith("per_") and len(p1["id"]) == 28
    assert p1["display_name"] == SENTINEL_PERSON
    assert p1["aliases"] == [SENTINEL_ALIAS, "Colleague"]
    assert (p1["birthday_month"], p1["birthday_day"], p1["birthday_year"]) == (
        4,
        12,
        1990,
    )
    assert p1["last_contact_at"] == "2026-12-20T15:00:00.000+00:00"
    assert p1["last_contact_source"] == "imessage"
    assert p1["contact_interval_days"] == 42
    assert p1["version"] == 1
    assert p1["active_commitments"] == 0

    # Update preserves last_contact_source when last_contact_at is omitted, and
    # clears birthday_year automatically when month+day are cleared together.
    p1_v2 = pm.change(
        {
            "op": "person.update",
            "id": p1["id"],
            "birthday_month": None,
            "birthday_day": None,
            "contact_interval_days": None,
        },
        expected_version=1,
        source_channel="operator",
        now=NOW + timedelta(minutes=1),
    )
    assert p1_v2["version"] == 2
    assert (
        p1_v2["birthday_month"],
        p1_v2["birthday_day"],
        p1_v2["birthday_year"],
    ) == (None, None, None)
    assert p1_v2["last_contact_source"] == "imessage"
    assert p1_v2["contact_interval_days"] is None

    # Clearing last_contact_at also clears last_contact_source.
    p1_v3 = pm.change(
        {"op": "person.update", "id": p1["id"], "last_contact_at": None},
        expected_version=2,
        source_channel="operator",
        now=NOW + timedelta(minutes=2),
    )
    assert p1_v3["version"] == 3
    assert p1_v3["last_contact_at"] is None
    assert p1_v3["last_contact_source"] is None

    # Dated operator_to_person commitment.
    c_out = pm.change(
        {
            "op": "commitment.create",
            "person_id": p1["id"],
            "direction": "operator_to_person",
            "summary": SENTINEL_SUMMARY,
            "due_at": "2026-12-25T12:00:00-05:00",
        },
        source_channel="web",
        source_event_id="evt_1234",
        now=NOW,
    )
    assert c_out["id"].startswith("cmt_") and len(c_out["id"]) == 28
    assert c_out["direction"] == "operator_to_person"
    assert c_out["due_at"] == "2026-12-25T17:00:00.000+00:00"
    assert c_out["review_on"] is None
    assert c_out["status"] == "active"
    assert c_out["source_channel"] == "web"
    assert c_out["source_event_id"] == "evt_1234"
    assert c_out["completed_at"] is None
    assert c_out["person_name"] == SENTINEL_PERSON

    # Undated person_to_operator commitment via unambiguous person_name: gets
    # default review_on (today + 7 days), never a fabricated due_at.
    c_in = pm.change(
        {
            "op": "commitment.create",
            "person_name": SENTINEL_ALIAS.lower(),
            "direction": "person_to_operator",
            "summary": "Send the revised schedule",
        },
        source_channel="imessage",
        source_event_id="evt_5678",
        now=NOW,
    )
    assert c_in["person_id"] == p1["id"]
    assert c_in["direction"] == "person_to_operator"
    assert c_in["due_at"] is None
    assert c_in["review_on"] == "2026-12-28"

    # Snooze via snooze_days moves review_on deterministically.
    c_in_v2 = pm.change(
        {"op": "commitment.update", "id": c_in["id"], "snooze_days": 10},
        expected_version=1,
        now=NOW,
    )
    assert c_in_v2["version"] == 2
    assert c_in_v2["review_on"] == "2026-12-31"

    # Clearing due_at on a dated active commitment assigns default review_on.
    c_out_v2 = pm.change(
        {"op": "commitment.update", "id": c_out["id"], "due_at": None},
        expected_version=1,
        now=NOW,
    )
    assert c_out_v2["due_at"] is None
    assert c_out_v2["review_on"] == "2026-12-28"
    assert c_out_v2["version"] == 2

    # Completing sets completed_at and hides it from default active list.
    c_out_done = pm.change(
        {"op": "commitment.complete", "id": c_out["id"]},
        expected_version=2,
        now=NOW + timedelta(hours=1),
    )
    assert c_out_done["status"] == "completed"
    assert c_out_done["completed_at"] == "2026-12-21T16:30:00.000+00:00"
    assert c_out_done["version"] == 3

    active_list = pm.query({"op": "commitment.list", "person_id": p1["id"]})
    assert [c["id"] for c in active_list["commitments"]] == [c_in["id"]]
    all_list = pm.query(
        {"op": "commitment.list", "person_id": p1["id"], "status": "all"}
    )
    assert [c["id"] for c in all_list["commitments"]] == [c_in["id"], c_out["id"]]

    # Person detail shows bounded active commitments only.
    detail = pm.query({"op": "person.get", "id": p1["id"]})
    assert detail["active_commitments"] == 1
    assert [c["id"] for c in detail["commitments"]] == [c_in["id"]]
    assert detail["commitments_truncated"] is False

    # Insert a synthetic contact_identities row directly to prove ON DELETE CASCADE
    # works on both commitments and the identity-ready table.
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(
            "INSERT INTO contact_identities (id,person_id,kind,normalized_value,created_at) "
            "VALUES ('cid_1', ?, 'email', 'synthetic@example.invalid', '2026-12-21T00:00:00Z')",
            (p1["id"],),
        )

    deleted = pm.change({"op": "person.delete", "id": p1["id"]}, expected_version=3)
    assert deleted["deleted"] is True
    assert deleted["id"] == p1["id"]
    assert deleted["deleted_commitments"] == 2
    assert set(deleted["retained_stores"]) == set(pm.RETAINED_STORES)
    assert "separate retention" in deleted["retention_note"]
    assert rows("SELECT * FROM people") == []
    assert rows("SELECT * FROM commitments") == []
    assert rows("SELECT * FROM contact_identities") == []


def test_search_bounds_and_unicode_matching(store):
    created = []
    for idx in range(25):
        person = pm.change(
            {
                "op": "person.create",
                "display_name": f"Person {idx:02d}",
                "aliases": [f"Alias_{idx:02d}"],
            },
            now=NOW,
        )
        created.append(person)
    special = pm.change(
        {
            "op": "person.create",
            "display_name": "Renée Example",
            "aliases": ["100% Reliable"],
        },
        now=NOW,
    )

    # Default list is bounded to 20 items, deterministic order, with next_offset.
    page1 = pm.query({"op": "person.list"})
    assert len(page1["people"]) == 20
    assert page1["total"] == 26
    assert page1["next_offset"] == 20
    assert "commitments" not in page1["people"][0]

    page2 = pm.query({"op": "person.list", "offset": 20})
    assert len(page2["people"]) == 6
    assert page2["next_offset"] is None

    # Unicode casefold search and literal % / JSON punctuation (no LIKE wildcard or JSON noise).
    assert [
        p["id"] for p in pm.query({"op": "person.list", "q": "renée"})["people"]
    ] == [special["id"]]
    assert [
        p["id"] for p in pm.query({"op": "person.list", "q": "100%"})["people"]
    ] == [special["id"]]
    assert pm.query({"op": "person.list", "q": "["})["people"] == []
    assert pm.query({"op": "person.list", "q": '"'})["people"] == []

    # Person detail caps embedded active commitments at DETAIL_COMMITMENTS_LIMIT.
    target = created[0]["id"]
    for idx in range(pm.DETAIL_COMMITMENTS_LIMIT + 3):
        pm.change(
            {
                "op": "commitment.create",
                "person_id": target,
                "direction": "operator_to_person",
                "summary": f"Promise {idx:02d}",
            },
            now=NOW,
        )
    detail = pm.query({"op": "person.get", "id": target})
    assert detail["active_commitments"] == pm.DETAIL_COMMITMENTS_LIMIT + 3
    assert len(detail["commitments"]) == pm.DETAIL_COMMITMENTS_LIMIT
    assert detail["commitments_truncated"] is True


def test_ambiguous_target_blocks_writes_and_reads_safely(store):
    first = pm.change(
        {"op": "person.create", "display_name": "Alex One", "aliases": ["Alex"]},
        now=NOW,
    )
    second = pm.change(
        {"op": "person.create", "display_name": "Alex Two", "aliases": ["Alex"]},
        now=NOW,
    )
    assert len(pm.query({"op": "person.list", "q": "Alex"})["people"]) == 2

    with pytest.raises(pm.PersonalManagerError) as err:
        pm.query({"op": "person.get", "name": "alex"})
    assert err.value.code == "ambiguous_target"
    assert "Alex One" not in err.value.detail and "Alex Two" not in err.value.detail

    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(
            {
                "op": "commitment.create",
                "person_name": "Alex",
                "direction": "operator_to_person",
                "summary": "Send slides",
            },
            now=NOW,
        )
    assert err.value.code == "ambiguous_target"
    assert rows("SELECT * FROM commitments") == []

    with pytest.raises(pm.PersonalManagerError) as err:
        pm.query({"op": "commitment.list", "person_name": "Alex"})
    assert err.value.code == "ambiguous_target"

    # Exact display name or opaque id still resolves unambiguously.
    assert pm.query({"op": "person.get", "name": "Alex One"})["id"] == first["id"]
    created = pm.change(
        {
            "op": "commitment.create",
            "person_id": second["id"],
            "direction": "person_to_operator",
            "summary": "Share draft",
        },
        now=NOW,
    )
    assert created["person_id"] == second["id"]


@pytest.mark.parametrize(
    "command",
    [
        {
            "op": "person.create",
            "display_name": "X",
            "birthday_month": 2,
            "birthday_day": 30,
        },
        {
            "op": "person.create",
            "display_name": "X",
            "birthday_month": 4,
            "birthday_day": 31,
        },
        {
            "op": "person.create",
            "display_name": "X",
            "birthday_month": 2,
            "birthday_day": 29,
            "birthday_year": 2025,
        },
        {
            "op": "person.create",
            "display_name": "X",
            "birthday_month": 2,
            "birthday_day": 29,
            "birthday_year": 1900,
        },
        {"op": "person.create", "display_name": "X", "birthday_month": 4},
        {"op": "person.create", "display_name": "X", "birthday_day": 12},
        {"op": "person.create", "display_name": "X", "birthday_year": 1990},
        {
            "op": "person.create",
            "display_name": "X",
            "birthday_month": 13,
            "birthday_day": 1,
        },
        {
            "op": "person.create",
            "display_name": "X",
            "birthday_month": 1,
            "birthday_day": 1,
            "birthday_year": 1899,
        },
        {
            "op": "person.create",
            "display_name": "X",
            "birthday_month": 1,
            "birthday_day": 1,
            "birthday_year": 2101,
        },
        {
            "op": "person.create",
            "display_name": "X",
            "last_contact_at": "2026-12-21T15:30:00",
        },
        {"op": "person.create", "display_name": "X", "last_contact_at": "2026-12-21"},
        {
            "op": "person.create",
            "display_name": "X",
            "last_contact_at": "20261221T153000Z",
        },
        {
            "op": "person.create",
            "display_name": "X",
            "last_contact_at": "2026-02-29T12:00:00Z",
        },
        {
            "op": "person.create",
            "display_name": "X",
            "last_contact_at": "2026-12-21T12:00:00+24:00",
        },
        {
            "op": "person.create",
            "display_name": "X",
            "last_contact_at": "1899-12-31T23:59:59Z",
        },
        {"op": "person.create", "display_name": "X", "last_contact_at": ""},
    ],
)
def test_malformed_dates_fail_with_invalid_date(store, command):
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(command, now=NOW)
    assert err.value.code == "invalid_date"


def test_commitment_dates_and_leap_day_policy(store):
    person = pm.change(
        {
            "op": "person.create",
            "display_name": "Leap Person",
            "birthday_month": 2,
            "birthday_day": 29,
        },
        now=NOW,
    )
    assert (
        person["birthday_month"],
        person["birthday_day"],
        person["birthday_year"],
    ) == (2, 29, None)
    # Adding a non-leap year onto an existing Feb 29 birthday fails on merged validation.
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(
            {"op": "person.update", "id": person["id"], "birthday_year": 2025},
            expected_version=1,
        )
    assert err.value.code == "invalid_date"

    # Leap-day occurrence helper: March 1 default, Feb 28 opt-in, Feb 29 in leap years.
    assert pm.birthday_occurrence(2, 29, 2024) == date(2024, 2, 29)
    assert pm.birthday_occurrence(2, 29, 2026) == date(2026, 3, 1)
    assert pm.birthday_occurrence(2, 29, 2026, leap_day_policy="february_28") == date(
        2026, 2, 28
    )

    for bad_fields in (
        {"due_at": "2026-12-25T10:00:00"},
        {"due_at": "2026-12-25"},
        {"review_on": "2026-02-29"},
        {"review_on": "2026-12-25T00:00:00Z"},
        {"review_on": "2026-1-5"},
    ):
        with pytest.raises(pm.PersonalManagerError) as err:
            pm.change(
                {
                    "op": "commitment.create",
                    "person_id": person["id"],
                    "direction": "operator_to_person",
                    "summary": "Check date",
                    **bad_fields,
                },
                now=NOW,
            )
        assert err.value.code == "invalid_date"

    for bad_query in (
        {"op": "commitment.list", "due_before": "2026-12-25"},
        {"op": "commitment.list", "review_before": "2026-02-29"},
    ):
        with pytest.raises(pm.PersonalManagerError) as err:
            pm.query(bad_query)
        assert err.value.code == "invalid_date"


@pytest.mark.parametrize(
    "bad_text",
    [
        "Name\x00Hidden",
        "Name\x07Bell",
        "Name\x1b[31mRed",
        "Line1\nLine2",
        "Line1\rLine2",
        "Tab\tHere",
        "Del\x7fChar",
        "Zero\u200bWidth",
        "BiDi\u202eOverride",
        "Sep\u2028Line",
        "Surrogate\ud800Bad",
    ],
)
def test_unsupported_control_and_format_characters_are_rejected(store, bad_text):
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change({"op": "person.create", "display_name": bad_text})
    assert err.value.code == "unsupported_control"

    with pytest.raises(pm.PersonalManagerError) as err:
        pm.query({"op": "person.list", "q": bad_text})
    assert err.value.code == "unsupported_control"


def test_oversized_text_invalid_state_and_forbidden_fields(store):
    # Char limit and UTF-8 byte limit.
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(
            {
                "op": "person.create",
                "display_name": "a" * (pm.MAX_DISPLAY_NAME_CHARS + 1),
            }
        )
    assert err.value.code == "text_too_long"
    with pytest.raises(pm.PersonalManagerError) as err:
        # 100 4-byte characters = 400 UTF-8 bytes > 360 bytes even though <= 120 chars.
        pm.change({"op": "person.create", "display_name": "\U0001f600" * 100})
    assert err.value.code == "text_too_long"

    person = pm.change({"op": "person.create", "display_name": "Target"}, now=NOW)
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "s" * (pm.MAX_SUMMARY_CHARS + 1),
            },
            now=NOW,
        )
    assert err.value.code == "text_too_long"

    # Forbidden raw source text and sensitive / server-owned fields.
    for extra in (
        {"raw_text": "full chat transcript"},
        {"email": "user@example.invalid"},
        {"phone": "synthetic-phone-value"},
        {"address": "synthetic-address-value"},
        {"location": "0,0"},
        {"medical": "note"},
        {"financial": "note"},
        {"last_contact_source": "email"},
        {"version": 1},
        {"expected_version": 1},
    ):
        with pytest.raises(pm.PersonalManagerError) as err:
            pm.change({"op": "person.create", "display_name": "Safe", **extra})
        assert err.value.code == "invalid_params"

    # Strict types: bools are not ints, cadence 7..730, <=10 aliases.
    for bad in (
        {"op": "person.create", "display_name": "Safe", "contact_interval_days": 6},
        {"op": "person.create", "display_name": "Safe", "contact_interval_days": 731},
        {"op": "person.create", "display_name": "Safe", "contact_interval_days": True},
        {
            "op": "person.create",
            "display_name": "Safe",
            "birthday_month": True,
            "birthday_day": 1,
        },
        {
            "op": "person.create",
            "display_name": "Safe",
            "aliases": [f"a{i}" for i in range(11)],
        },
    ):
        with pytest.raises(pm.PersonalManagerError) as err:
            pm.change(bad)
        assert err.value.code == "invalid_params"

    # Commitment state transitions and invalid_state checks.
    cmt = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Review notes",
        },
        now=NOW,
    )
    # Clearing review_on on an active undated commitment fails with invalid_state.
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(
            {"op": "commitment.update", "id": cmt["id"], "review_on": None},
            expected_version=1,
        )
    assert err.value.code == "invalid_state"

    # Completing via update fails with invalid_state.
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(
            {"op": "commitment.update", "id": cmt["id"], "status": "completed"},
            expected_version=1,
        )
    assert err.value.code == "invalid_state"

    done = pm.change({"op": "commitment.complete", "id": cmt["id"]}, expected_version=1)
    assert done["version"] == 2 and done["status"] == "completed"

    # Completing or editing an already completed commitment fails with invalid_state.
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change({"op": "commitment.complete", "id": cmt["id"]}, expected_version=2)
    assert err.value.code == "invalid_state"
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(
            {"op": "commitment.update", "id": cmt["id"], "snooze_days": 3},
            expected_version=2,
        )
    assert err.value.code == "invalid_state"

    # Deleting a completed commitment is allowed at its current version.
    deleted = pm.change(
        {"op": "commitment.delete", "id": cmt["id"]}, expected_version=2
    )
    assert deleted["deleted"] is True

    # Canceling an active commitment leaves completed_at None and blocks later edits/complete.
    cmt2 = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "person_to_operator",
            "summary": "Share report",
            "due_at": "2026-12-24T12:00:00Z",
        },
        now=NOW,
    )
    canceled = pm.change(
        {"op": "commitment.update", "id": cmt2["id"], "status": "canceled"},
        expected_version=1,
        now=NOW,
    )
    assert canceled["status"] == "canceled" and canceled["completed_at"] is None
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change({"op": "commitment.complete", "id": cmt2["id"]}, expected_version=2)
    assert err.value.code == "invalid_state"

    # Strict non-null query fields and date filters on commitment.list.
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.query({"op": "person.list", "limit": None})
    assert err.value.code == "invalid_params"
    dated_early = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Early item",
            "due_at": "2026-12-22T12:00:00Z",
        },
        now=NOW,
    )
    dated_late = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Late item",
            "due_at": "2026-12-30T12:00:00Z",
        },
        now=NOW,
    )
    undated = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "person_to_operator",
            "summary": "Review item",
            "review_on": "2026-12-23",
        },
        now=NOW,
    )
    due_filtered = pm.query(
        {"op": "commitment.list", "due_before": "2026-12-25T00:00:00Z"}
    )
    assert [c["id"] for c in due_filtered["commitments"]] == [dated_early["id"]]
    review_filtered = pm.query({"op": "commitment.list", "review_before": "2026-12-24"})
    assert [c["id"] for c in review_filtered["commitments"]] == [undated["id"]]
    ordered = pm.query({"op": "commitment.list"})
    assert [c["id"] for c in ordered["commitments"]] == [
        dated_early["id"],
        dated_late["id"],
        undated["id"],
    ]


def test_store_record_limits(store, monkeypatch):
    monkeypatch.setattr(pm, "MAX_PEOPLE", 1)
    monkeypatch.setattr(pm, "MAX_COMMITMENTS", 1)
    person = pm.change({"op": "person.create", "display_name": "One"}, now=NOW)
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change({"op": "person.create", "display_name": "Two"}, now=NOW)
    assert err.value.code == "limit"
    pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "First",
        },
        now=NOW,
    )
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "Second",
            },
            now=NOW,
        )
    assert err.value.code == "limit"


# --- Structured-text privacy validation ---------------------------------------

_PROHIBITED_SAMPLES = (
    ("phone_e164", "+1-555-010-0199", "555-010-0199"),
    ("phone_paren", "Reach at (555) 014-8291", "014-8291"),
    ("phone_local", "Call 555-0199 before Friday", "555-0199"),
    ("contact_handle", "Ping @synthetic_handle tomorrow", "synthetic_handle"),
    ("contact_signal", "Signal: synthetic.01", "synthetic.01"),
    ("email", "person@example.invalid", "example.invalid"),
    ("email_sentence", "Send draft to person@example.invalid", "example.invalid"),
    ("email_mailto", "mailto:person@example.invalid", "example.invalid"),
    ("postal_street", "742 Evergreen Terrace", "Evergreen"),
    ("postal_unit", "Drop off at 123 Maple Street, Apt 4B", "Maple"),
    ("postal_pobox", "Mail to PO Box 4821", "4821"),
    ("postal_zip", "Ship to Springfield, IL 62704", "62704"),
    ("gps_decimal", "Meet at 37.7749, -122.4194", "37.7749"),
    ("gps_cardinal", "Location: 40.7128° N, 74.0060° W", "40.7128"),
    (
        "raw_timestamp",
        "[2026-12-21 10:15] Operator: send the draft",
        "10:15",
    ),
    ("raw_headers", "From: Sender Subject: Draft follow-up", "Sender"),
    ("raw_blockquote", "> Can you send the draft Friday?", "draft Friday"),
    ("raw_label", "Transcript: promised to share notes", "share notes"),
    (
        "raw_reply_marker",
        '[in reply to your message: "send the draft"]',
        "send the draft",
    ),
    ("raw_quoted_turn", '"Please send the draft Friday"', "draft Friday"),
    ("raw_attributed_quote", 'They texted: "I will send it soon"', "send it soon"),
    (
        "raw_channel_prefix",
        "iMessage from Alex: can you send the file",
        "send the file",
    ),
    ("raw_json_blob", '{"body":"copied turn text"}', "copied turn text"),
    ("medical_allergy", "Allergic to peanuts", "peanuts"),
    ("medical_label", "Diagnosis: asthma", "asthma"),
    (
        "medical_diagnosis",
        "Diagnosed with hypertension, takes 20mg daily",
        "hypertension",
    ),
    ("medical_vitals", "Blood type O+, blood pressure 120/80", "120/80"),
    ("medical_surgery", "Check in after knee surgery", "surgery"),
    ("medical_rx", "Pick up diabetes prescription refill", "diabetes"),
    ("financial_salary", "Salary $185,000, credit score 780", "185,000"),
    ("financial_score", "Credit score 780", "780"),
    ("financial_balance", "Account balance is 4800", "4800"),
    ("financial_ssn", "SSN 123-45-6789", "123-45-6789"),
    ("financial_card", "Card 4111-1111-1111-1111", "4111-1111"),
    (
        "financial_bank",
        "Routing number 021000021 account 9876543210",
        "9876543210",
    ),
    ("financial_currency", "Owes $4,500 on loan balance", "4,500"),
    (
        "sensitive_profile",
        "Political affiliation: independent, sentiment score positive",
        "independent",
    ),
    (
        "credential",
        "api_key=sk-synth1234567890abcdef",
        "sk-synth1234567890abcdef",
    ),
)

_NON_NAME_SAMPLES = (
    ("digits_only", "1234567", "1234567"),
    ("colon_profile", "Jordan: private profile note", "private"),
    (
        "prose_sentence",
        "Jordan Example who promised to send the final draft next Friday morning",
        "promised",
    ),
    ("url", "https://example.invalid/profile", "example.invalid"),
)


def _assert_safe_error_blob(blob: str, submitted: str, marker: str) -> None:
    assert submitted not in blob
    assert marker not in blob


_UNICODE_PROHIBITED_SAMPLES = (
    ("width_email", "fixture＠example．invalid", "example．invalid"),
    ("width_phone", "＋１－０００－０１０－０１９９", "０１０－０１９９"),
    ("cyrillic_diagnosis", "Diаgnоsis Pending", "Diаgnоsis"),
    ("greek_allergy", "Αllergy Followup", "Αllergy"),
    ("confusable_contact", "Маiltо:fixture", "fixture"),
    ("confusable_credential", "аpi＿kеy＝fіxtureValue", "fіxtureValue"),
)

_CREDENTIAL_SAMPLES = (
    ("labeled_password", "password: fixture-only", "fixture-only"),
    ("labeled_password_is", "password is fixture-only", "fixture-only"),
    ("labeled_env_token", "DEMO_ACCESS_TOKEN=fixture-only", "fixture-only"),
    ("auth_header", "Authorization: Basic Zml4dHVyZTpkZW1v", "Zml4dHVyZTpkZW1v"),
    ("known_token", "sk-synthetic-fixture-only", "synthetic-fixture-only"),
)

_ACCEPTED_NAMES = (
    pytest.param("李明", "Ｍｉｎｇ", id="han-and-width-alias"),
    pytest.param("София Орлова", "Соня", id="cyrillic"),
    pytest.param("Ελένη Νικολάου", "Ελένη", id="greek"),
    pytest.param("ليلى", "لي لي", id="arabic"),
    pytest.param("Jose\u0301 Garci\u0301a", "J. R. García", id="decomposed-latin"),
)

_ACCEPTED_SUMMARIES = (
    "Request basic formatting changes",
    "Write basic documentation for the workshop",
    "Ask the bearer committee for the agenda",
    "Review the password issue tracker",
    "Arrange allergy-friendly catering",
    "Review the hospital fundraiser draft",
    "Plan a physical-therapy workshop",
    "Plan a physical therapy workshop",
    "Organize a financial-literacy workshop",
    "Read the basic-income article",
    "Send the draft Friday",
    "Share the Q4 budget slides",
    "Review 3 slides on the way to the workshop",
    "Keep 2 people in the loop",
    "Confirm dinner reservation for Saturday",
    "Ask about moving to Seattle next summer",
    "Discuss the health of the CI pipeline",
    "Confirm mailing address before shipping card",
    "Send the Ｑ４ draft",
)

# The HTTP adapter has no person.get by name (only by ID). All other table
# operations below are public on all three seams.
_HTTP_PRIVACY_REQUESTS = {
    "person.create": ("POST", "people"),
    "person.update": ("PATCH", "people/{id}"),
    "person.list": ("GET", "people"),
    "commitment.create": ("POST", "commitments"),
    "commitment.update": ("PATCH", "commitments/{id}"),
    "commitment.list": ("GET", "commitments"),
}
_QUERY_OPS = {"person.list", "person.get", "commitment.list"}


@asynccontextmanager
async def _privacy_calls(surface):
    if surface == "module":

        async def call(op, **params):
            try:
                if op in _QUERY_OPS:
                    return None, pm.query({"op": op, **params})
                version = params.pop("expected_version", None)
                return None, pm.change(
                    {"op": op, **params}, expected_version=version, now=NOW
                )
            except pm.PersonalManagerError as err:
                return err.code, err.detail

        yield call
        return

    main, service, http, _ = await mounted()
    async with http:
        if surface == "http":

            async def call_http(op, **params):
                method, path = _HTTP_PRIVACY_REQUESTS[op]
                if "{id}" in path:
                    path = path.format(id=params.pop("id"))
                payload = {"params": params} if method == "GET" else {"json": params}
                response = await within(
                    http.request(method, f"/agent/api/{path}", **payload)
                )
                body = response.json()
                if response.status_code == 422:
                    return body["code"], body
                assert response.status_code == (201 if method == "POST" else 200)
                return None, body

            yield call_http
            return

        runner = runner_for_writes(service)
        tools = Tools({m.name: m for m in discover(REPO_ROOT)})
        auth = tools.begin_main(main.conversation_id, runner._mutate)[0]["headers"]
        mcp_app = FastAPI()
        mcp_app.post(MCP_PATH)(tools.endpoint)
        event = await main.enqueue(inbound("remember this", channel="web"))
        await running(main, event.id)
        with TestClient(mcp_app, headers=auth) as client:

            async def call_mcp(op, **params):
                if op in _QUERY_OPS:
                    result = _mcp_call(
                        client, NM_QUERY, {"resource": op, "params": params}
                    )
                else:
                    result = _mcp_call(
                        client, NM_WRITE, {"action": op, "params": params}
                    )
                if "error" in result:
                    return result["error"]["code"], result
                return None, result if op in _QUERY_OPS else result["receipt"]

            yield call_mcp


def _privacy_state():
    return {
        "people": rows("SELECT * FROM people ORDER BY id"),
        "commitments": rows("SELECT * FROM commitments ORDER BY id"),
        "contact_identities": rows("SELECT * FROM contact_identities ORDER BY id"),
        "audit_events": rows("SELECT * FROM audit_events ORDER BY rowid"),
    }


async def _check_prohibited(surface, sample, marker, *, name_only=False):
    async with _privacy_calls(surface) as call:
        safe = {"display_name": "Sample Person"}
        create = {"direction": "operator_to_person", "summary": "Send the draft"}
        code, person = await call("person.create", **safe)
        assert code is None
        code, commitment = await call(
            "commitment.create", person_id=person["id"], **create
        )
        assert code is None
        update_person = {"id": person["id"], "expected_version": 1}
        update_commitment = {"id": commitment["id"], "expected_version": 1}
        cases = [
            ("person.create", {"display_name": sample}),
            ("person.create", {**safe, "aliases": [sample]}),
            ("person.update", {**update_person, "display_name": sample}),
            ("person.update", {**update_person, "aliases": [sample]}),
        ]
        if not name_only:
            # Test summary first: the name grammar can reject contact punctuation
            # without exercising the privacy detector that summaries also need.
            cases.insert(
                0,
                (
                    "commitment.create",
                    {**create, "person_id": person["id"], "summary": sample},
                ),
            )
            cases += [
                ("commitment.update", {**update_commitment, "summary": sample}),
                ("commitment.create", {**create, "person_name": sample}),
                ("person.list", {"q": sample}),
                ("commitment.list", {"person_name": sample}),
            ]
            if surface != "http":
                cases.append(("person.get", {"name": sample}))
        before = _privacy_state()
        for op, payload in cases:
            code, body = await call(op, **payload)
            after = _privacy_state()
            changed = [table for table in before if before[table] != after[table]]
            assert not changed, (
                f"{surface} {op}: mutated {changed} (error code: {code})"
            )
            assert code == "prohibited_content", (surface, op, code)
            _assert_safe_error_blob(
                json.dumps(body, ensure_ascii=False), sample, marker
            )


def _privacy_rows(samples):
    return [pytest.param(sample, marker, id=label) for label, sample, marker in samples]


@pytest.mark.parametrize("sample,marker", _privacy_rows(_UNICODE_PROHIBITED_SAMPLES))
def test_structured_text_privacy_normalizes_unicode_for_inspection(
    store, sample, marker
):
    asyncio.run(within(_check_prohibited("module", sample, marker)))


@pytest.mark.parametrize("surface", ("http", "mcp"))
@pytest.mark.parametrize("sample,marker", _privacy_rows(_UNICODE_PROHIBITED_SAMPLES))
def test_public_adapters_share_unicode_privacy_enforcement(
    store, surface, sample, marker
):
    asyncio.run(within(_check_prohibited(surface, sample, marker)))


@pytest.mark.parametrize("surface", ("module", "http", "mcp"))
@pytest.mark.parametrize(
    "sample,marker", _privacy_rows(_PROHIBITED_SAMPLES + _CREDENTIAL_SAMPLES)
)
def test_structured_text_privacy_rejects_prohibited_values(
    store, surface, sample, marker
):
    asyncio.run(within(_check_prohibited(surface, sample, marker)))


@pytest.mark.parametrize("sample,marker", _privacy_rows(_NON_NAME_SAMPLES))
def test_structured_text_privacy_requires_name_shape(store, sample, marker):
    asyncio.run(within(_check_prohibited("module", sample, marker, name_only=True)))


@pytest.mark.parametrize("surface", ("module", "http", "mcp"))
@pytest.mark.parametrize("name,alias", _ACCEPTED_NAMES)
def test_multilingual_names_are_preserved(store, surface, name, alias):
    async def check():
        async with _privacy_calls(surface) as call:
            code, person = await call(
                "person.create", display_name=name, aliases=[alias]
            )
            assert code is None
            assert person["display_name"] == name
            assert person["aliases"] == [alias]
            code, result = await call("person.list", q=alias)
            assert code is None
            assert result["people"][0]["display_name"] == name
            assert result["people"][0]["aliases"] == [alias]

    asyncio.run(within(check()))


@pytest.mark.parametrize("surface", ("module", "http", "mcp"))
@pytest.mark.parametrize(
    "summary", _ACCEPTED_SUMMARIES, ids=lambda text: text.lower().replace(" ", "-")
)
def test_benign_summaries_are_not_credentials(store, surface, summary):
    async def check():
        async with _privacy_calls(surface) as call:
            code, person = await call("person.create", display_name="Sample Person")
            assert code is None
            code, commitment = await call(
                "commitment.create",
                person_id=person["id"],
                direction="operator_to_person",
                summary=summary,
            )
            assert code is None, (
                f"{surface} commitment.create refused an ordinary summary: {code}"
            )
            assert commitment["summary"] == summary
            assert rows("SELECT summary FROM commitments") == [{"summary": summary}]

    asyncio.run(within(check()))


# --- MCP adapter + runner audit -----------------------------------------------


def test_mcp_queries_writes_cas_audit_and_bounds(store):
    async def check():
        main, service, http_client, _ = await mounted()
        runner = runner_for_writes(service)
        tools = Tools({m.name: m for m in discover(REPO_ROOT)})

        async def mutate(validated, headers):
            return await runner._mutate(validated, headers)

        auth = tools.begin_main(main.conversation_id, mutate)[0]["headers"]
        mcp_app = FastAPI()
        mcp_app.post(MCP_PATH)(tools.endpoint)

        # Simulate an active iMessage turn so provenance records channel + event_id.
        event = await main.enqueue(inbound("remember this", channel="imessage"))
        await running(main, event.id)

        try:
            with TestClient(mcp_app, headers=auth) as client:
                # Describe returns closed schemas with explicit no-raw-text warnings.
                for name, expected_kind in (
                    ("person.list", "query"),
                    ("person.get", "query"),
                    ("commitment.list", "query"),
                    ("commitment.get", "query"),
                    ("person.create", "write"),
                    ("person.update", "write"),
                    ("person.delete", "write"),
                    ("commitment.create", "write"),
                    ("commitment.update", "write"),
                    ("commitment.complete", "write"),
                    ("commitment.delete", "write"),
                ):
                    desc = _mcp_call(client, NM_DESCRIBE, {"name": name})
                    assert desc["kind"] == expected_kind
                    assert desc["params_schema"]["additionalProperties"] is False
                    if name in ("person.create", "commitment.create"):
                        assert "raw source text" in desc["description"].lower()

                # Wrong tool checks for both directions.
                wrong_q = _mcp_call(
                    client, NM_QUERY, {"resource": "person.create", "params": {}}
                )
                assert wrong_q["error"]["code"] == "wrong_tool"
                assert wrong_q["error"]["hint"] == "Use nm_write."
                wrong_w = _mcp_call(
                    client, NM_WRITE, {"action": "person.list", "params": {}}
                )
                assert wrong_w["error"]["code"] == "wrong_tool"
                assert wrong_w["error"]["hint"] == "Use nm_query."

                # MCP list cap (30 max, default 20).
                over_limit = _mcp_call(
                    client,
                    NM_QUERY,
                    {"resource": "person.list", "params": {"limit": 31}},
                )
                assert over_limit["error"]["code"] == "invalid_params"

                # Invalid inputs refused BEFORE audit (forbidden field, bad date, control char, oversized).
                for bad_params, expected_code in (
                    (
                        {
                            "display_name": SENTINEL_PERSON,
                            "phone": "synthetic-phone-value",
                        },
                        "invalid_params",
                    ),
                    (
                        {
                            "display_name": SENTINEL_PERSON,
                            "birthday_month": 2,
                            "birthday_day": 30,
                        },
                        "invalid_date",
                    ),
                    ({"display_name": f"{SENTINEL_PERSON}\x00"}, "unsupported_control"),
                    ({"display_name": "x" * 200}, "text_too_long"),
                ):
                    refused = _mcp_call(
                        client,
                        NM_WRITE,
                        {"action": "person.create", "params": bad_params},
                    )
                    assert refused["error"]["code"] == expected_code
                    assert SENTINEL_PERSON not in json.dumps(refused)

                assert rows("SELECT * FROM audit_events") == []

                # Create person via MCP: receipt has record + read_after, provenance is imessage.
                created = _mcp_call(
                    client,
                    NM_WRITE,
                    {
                        "action": "person.create",
                        "params": {
                            "display_name": SENTINEL_PERSON,
                            "aliases": [SENTINEL_ALIAS],
                            "last_contact_at": "2026-12-21T14:00:00Z",
                        },
                    },
                )
                assert created["ok"] is True
                person = created["receipt"]
                assert person["read_after"] == "person.list"
                assert person["last_contact_source"] == "imessage"
                assert person["version"] == 1

                # Query back via person.list and person.get.
                listed = _mcp_call(
                    client,
                    NM_QUERY,
                    {"resource": "person.list", "params": {"q": SENTINEL_ALIAS}},
                )
                assert [p["id"] for p in listed["people"]] == [person["id"]]

                fetched = _mcp_call(
                    client,
                    NM_QUERY,
                    {"resource": "person.get", "params": {"id": person["id"]}},
                )
                assert fetched["id"] == person["id"]

                # Create commitment via MCP: captures active event provenance.
                cmt_res = _mcp_call(
                    client,
                    NM_WRITE,
                    {
                        "action": "commitment.create",
                        "params": {
                            "person_id": person["id"],
                            "direction": "operator_to_person",
                            "summary": SENTINEL_SUMMARY,
                        },
                    },
                )
                assert cmt_res["ok"] is True
                cmt = cmt_res["receipt"]
                assert cmt["read_after"] == "commitment.list"
                assert cmt["source_channel"] == "imessage"
                assert cmt["source_event_id"] == event.id

                # Update + stale CAS conflict returns conflict + read_after + hint.
                upd = _mcp_call(
                    client,
                    NM_WRITE,
                    {
                        "action": "commitment.update",
                        "params": {
                            "id": cmt["id"],
                            "expected_version": 1,
                            "snooze_days": 5,
                        },
                    },
                )
                assert upd["ok"] is True and upd["receipt"]["version"] == 2
                assert upd["receipt"]["read_after"] == "commitment.get"

                stale = _mcp_call(
                    client,
                    NM_WRITE,
                    {
                        "action": "commitment.complete",
                        "params": {"id": cmt["id"], "expected_version": 1},
                    },
                )
                assert stale["error"]["code"] == "conflict"
                assert stale["error"]["read_after"] == "commitment.get"
                assert "commitment.get" in stale["error"]["hint"]

                # Complete at current version, then delete person (cascades commitment).
                done = _mcp_call(
                    client,
                    NM_WRITE,
                    {
                        "action": "commitment.complete",
                        "params": {"id": cmt["id"], "expected_version": 2},
                    },
                )
                assert done["ok"] is True and done["receipt"]["status"] == "completed"

                deleted = _mcp_call(
                    client,
                    NM_WRITE,
                    {
                        "action": "person.delete",
                        "params": {"id": person["id"], "expected_version": 1},
                    },
                )
                assert deleted["ok"] is True
                assert deleted["receipt"]["deleted"] is True
                assert deleted["receipt"]["deleted_commitments"] == 1
                assert deleted["receipt"]["read_after"] == "person.get"
                assert "sqlite_backups" in deleted["receipt"]["retained_stores"]

                # Missing record returns not_found.
                gone = _mcp_call(
                    client,
                    NM_QUERY,
                    {"resource": "commitment.get", "params": {"id": cmt["id"]}},
                )
                assert gone["error"]["code"] == "not_found"
        finally:
            await http_client.aclose()

        audit_rows = rows(
            "SELECT type,tool,summary,result FROM audit_events ORDER BY rowid"
        )
        assert [(r["type"], r["tool"], r["result"]) for r in audit_rows] == [
            ("dispatched", "person.create", None),
            ("result", "person.create", "done"),
            ("dispatched", "commitment.create", None),
            ("result", "commitment.create", "done"),
            ("dispatched", "commitment.update", None),
            ("result", "commitment.update", "done"),
            ("dispatched", "commitment.complete", None),
            ("result", "commitment.complete", "stale"),
            ("dispatched", "commitment.complete", None),
            ("result", "commitment.complete", "done"),
            ("dispatched", "person.delete", None),
            ("result", "person.delete", "done"),
        ]
        # Audit summaries are strictly fixed and content-free.
        audit_blob = json.dumps(audit_rows)
        for sentinel in (SENTINEL_PERSON, SENTINEL_ALIAS, SENTINEL_SUMMARY):
            assert sentinel not in audit_blob
        assert audit_rows[0]["summary"] == "Create person record (person.create)"
        assert (
            audit_rows[2]["summary"] == "Create commitment record (commitment.create)"
        )
        assert (
            audit_rows[7]["summary"]
            == "Conflict: read commitment.get before trying again"
        )

    asyncio.run(within(check()))


def test_mcp_database_busy_returns_safe_error(store, monkeypatch):
    def busy(*_args, **_kwargs):
        raise DatabaseBusy("database is busy; retry shortly.")

    monkeypatch.setattr(pm, "apply_change", busy)
    prepared = personal_tools.ACTIONS["person.create"].prepare({"display_name": "Busy"})
    assert prepared.run() == {
        "error": "database_busy",
        "detail": "database is busy; retry shortly.",
        "read_after": "person.list",
    }
    monkeypatch.setattr(pm, "query", busy)
    assert personal_tools.QUERIES["person.list"].run({}) == {
        "error": "database_busy",
        "detail": "database is busy; retry shortly.",
    }


# --- HTTP adapter + operator audit + RequestGuard -----------------------------


def test_http_routes_cas_errors_audit_and_busy(store, monkeypatch):
    async def check():
        main, _service, client, _ = await mounted()
        async with client:
            # Validation errors before store write no audit row.
            r = await within(
                client.post(
                    "/agent/api/people",
                    json={"display_name": SENTINEL_PERSON, "raw_text": "nope"},
                )
            )
            assert (r.status_code, r.json()["code"]) == (422, "invalid_params")

            r = await within(
                client.post(
                    "/agent/api/people",
                    content=b'{"display_name":"A","display_name":"B"}',
                    headers={"content-type": "application/json"},
                )
            )
            assert (r.status_code, r.json()["code"]) == (422, "invalid_params")

            r = await within(
                client.post(
                    "/agent/api/people",
                    content=b"{" + b" " * (70 * 1024) + b"}",
                    headers={"content-type": "application/json"},
                )
            )
            assert (r.status_code, r.json()["code"]) == (413, "too_large")

            r = await within(
                client.post(
                    "/agent/api/people",
                    json={"display_name": "Bad\x00Name"},
                )
            )
            assert (r.status_code, r.json()["code"]) == (422, "unsupported_control")

            r = await within(
                client.post(
                    "/agent/api/people",
                    json={
                        "display_name": "Bad Date",
                        "birthday_month": 2,
                        "birthday_day": 30,
                    },
                )
            )
            assert (r.status_code, r.json()["code"]) == (422, "invalid_date")

            assert rows("SELECT * FROM audit_events") == []

            # Create + read + list + update + stale conflict.
            r = await within(
                client.post(
                    "/agent/api/people",
                    json={
                        "display_name": SENTINEL_PERSON,
                        "aliases": [SENTINEL_ALIAS],
                        "contact_interval_days": 30,
                    },
                )
            )
            assert r.status_code == 201
            person = r.json()
            assert person["version"] == 1

            r = await within(client.get(f"/agent/api/people/{person['id']}"))
            assert r.status_code == 200 and r.json()["display_name"] == SENTINEL_PERSON

            r = await within(
                client.get(
                    "/agent/api/people", params={"q": SENTINEL_ALIAS, "limit": "5"}
                )
            )
            assert r.status_code == 200 and len(r.json()["people"]) == 1

            # Forging id in PATCH body is rejected.
            r = await within(
                client.patch(
                    f"/agent/api/people/{person['id']}",
                    json={
                        "id": person["id"],
                        "expected_version": 1,
                        "display_name": "X",
                    },
                )
            )
            assert (r.status_code, r.json()["code"]) == (422, "invalid_params")

            r = await within(
                client.patch(
                    f"/agent/api/people/{person['id']}",
                    json={"expected_version": 1, "contact_interval_days": 60},
                )
            )
            assert r.status_code == 200 and r.json()["version"] == 2

            stale = await within(
                client.patch(
                    f"/agent/api/people/{person['id']}",
                    json={"expected_version": 1, "contact_interval_days": 90},
                )
            )
            assert (stale.status_code, stale.json()["code"]) == (409, "conflict")

            # Commitment create, list filters, snooze update, complete, invalid_state, delete.
            r = await within(
                client.post(
                    "/agent/api/commitments",
                    json={
                        "person_id": person["id"],
                        "direction": "person_to_operator",
                        "summary": SENTINEL_SUMMARY,
                    },
                )
            )
            assert r.status_code == 201
            cmt = r.json()
            assert cmt["source_channel"] == "operator" and cmt["review_on"] is not None

            r = await within(
                client.get(
                    "/agent/api/commitments",
                    params={"direction": "person_to_operator", "status": "active"},
                )
            )
            assert r.status_code == 200 and [
                c["id"] for c in r.json()["commitments"]
            ] == [cmt["id"]]

            r = await within(
                client.patch(
                    f"/agent/api/commitments/{cmt['id']}",
                    json={"expected_version": 1, "snooze_days": 7},
                )
            )
            assert r.status_code == 200 and r.json()["version"] == 2

            r = await within(
                client.post(
                    f"/agent/api/commitments/{cmt['id']}/complete",
                    json={"expected_version": 2},
                )
            )
            assert r.status_code == 200 and r.json()["status"] == "completed"

            r = await within(
                client.post(
                    f"/agent/api/commitments/{cmt['id']}/complete",
                    json={"expected_version": 3},
                )
            )
            assert (r.status_code, r.json()["code"]) == (409, "invalid_state")

            # Missing expected_version on DELETE is 422 before store.
            r = await within(client.delete(f"/agent/api/commitments/{cmt['id']}"))
            assert (r.status_code, r.json()["code"]) == (422, "invalid_params")

            r = await within(
                client.delete(
                    f"/agent/api/commitments/{cmt['id']}",
                    params={"expected_version": "3"},
                )
            )
            assert r.status_code == 200 and r.json()["deleted"] is True

            # Cascade delete person at current version.
            r = await within(
                client.delete(
                    f"/agent/api/people/{person['id']}",
                    params={"expected_version": "2"},
                )
            )
            assert r.status_code == 200 and r.json()["deleted"] is True

            # Missing person is 404.
            r = await within(client.get(f"/agent/api/people/{person['id']}"))
            assert (r.status_code, r.json()["code"]) == (404, "not_found")

            # DatabaseBusy maps to retryable 503 with Retry-After.
            def busy(*_args, **_kwargs):
                raise DatabaseBusy("database is busy; retry shortly.")

            monkeypatch.setattr(pm, "query", busy)
            r = await within(client.get("/agent/api/people"))
            assert r.status_code == 503
            assert r.json()["code"] == "database_busy"
            assert r.json()["retryable"] is True
            assert r.headers["retry-after"] == "1"

        audit_rows = await main._db(
            lambda db: [
                dict(row)
                for row in db.execute(
                    "SELECT type, tool, summary, result, actor FROM audit_events ORDER BY rowid"
                )
            ]
        )
        assert all(row["actor"] == "operator" for row in audit_rows)
        blob = json.dumps(audit_rows)
        for sentinel in (SENTINEL_PERSON, SENTINEL_ALIAS, SENTINEL_SUMMARY):
            assert sentinel not in blob
        assert any(
            row["tool"] == "person.update" and row["result"] == "stale"
            for row in audit_rows
        )

    asyncio.run(within(check()))


def test_http_personal_writes_refuse_cross_origin():
    from nm_svc_agent.app import no_store
    from nm_svc_agent.main_api import router as main_router
    from test_trust import request_status

    cross = [
        ("origin", "https://elsewhere.example.invalid"),
        ("sec-fetch-site", "cross-site"),
    ]
    assert request_status(agent_app, "POST", "/agent/api/people", cross) == 403
    assert request_status(agent_app, "PATCH", "/agent/api/people/per_x", cross) == 403
    assert request_status(agent_app, "DELETE", "/agent/api/people/per_x", cross) == 403
    assert request_status(agent_app, "POST", "/agent/api/commitments", cross) == 403
    assert (
        request_status(agent_app, "PATCH", "/agent/api/commitments/cmt_x", cross) == 403
    )
    assert (
        request_status(
            agent_app, "POST", "/agent/api/commitments/cmt_x/complete", cross
        )
        == 403
    )
    assert (
        request_status(agent_app, "DELETE", "/agent/api/commitments/cmt_x", cross)
        == 403
    )

    # Verify Cache-Control: no-store on personal manager reads.
    pm.initialize()
    check_app = FastAPI()
    check_app.middleware("http")(no_store)
    check_app.include_router(main_router)
    with TestClient(check_app) as client:
        for path in (
            "/agent/api/people",
            "/agent/api/people/due",
            "/agent/api/commitments",
        ):
            resp = client.get(path)
            assert resp.status_code == 200
            assert resp.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("path", "field", "value"),
    [
        ("people", "display_name", "Synth Person"),
        ("commitments", "summary", "Send the outline"),
    ],
)
def test_http_create_id_is_not_reused_after_delete(store, path, field, value):
    async def check():
        _main, _service, client, _ = await mounted()
        async with client:
            record_id = "57640145-0dae-4651-9035-39d40eb52a1c"
            url = f"/agent/api/{path}"
            target = f"{url}/{record_id}"
            payload = {"create_id": record_id, field: value}
            if path == "commitments":
                person = await client.post(
                    "/agent/api/people", json={"display_name": "Synth Parent"}
                )
                assert person.status_code == 201
                payload.update(
                    person_id=person.json()["id"], direction="operator_to_person"
                )
            assert (await client.get(target)).status_code == 404
            first, duplicate = await asyncio.gather(
                client.post(url, json=payload),
                client.post(url, json=payload | {field: "Edited draft"}),
            )
            saved = (await client.get(target)).json()
            assert (saved["id"], saved["version"]) == (record_id, 1)
            assert (await client.get(url)).json()["total"] == 1
            assert (
                await client.delete(target, params={"expected_version": 1})
            ).status_code == 200
            replay = await client.post(url, json=payload)
            assert replay.status_code == 410, replay.json()
            gone = await client.get(target)
            assert (gone.status_code, gone.json()["code"]) == (
                410,
                "create_id_consumed",
            )
            assert replay.json()["code"] == "create_id_consumed"
            assert (await client.get(url)).json()["total"] == 0
            for response in (first, duplicate):
                assert response.status_code == 201
                assert response.json()[field] == saved[field]
                assert (response.json()["id"], response.json()["version"]) == (
                    record_id,
                    1,
                )

    asyncio.run(within(check()))


# --- HTTP host calendar dates, DST, and complete due-soon projection (S4) -----


@pytest.mark.parametrize(
    ("host_tz", "expected_noon_utc"),
    [
        ("America/New_York", "2026-12-21T17:00:00.000+00:00"),
        ("Pacific/Auckland", "2026-12-20T23:00:00.000+00:00"),
        ("Pacific/Kiritimati", "2026-12-20T22:00:00.000+00:00"),
        ("Pacific/Honolulu", "2026-12-21T22:00:00.000+00:00"),
    ],
)
def test_http_host_calendar_dates_preserve_selected_date_and_s3_due(
    store, monkeypatch, host_tz, expected_noon_utc
):
    monkeypatch.setenv("NM_TZ", host_tz)
    now_host_day = datetime.fromisoformat(expected_noon_utc)
    # Create on the selected date so the creation floor does not skip the due-day stage.
    monkeypatch.setattr(
        pm,
        "_utc_now",
        lambda now=None: now_host_day if now is None else now.astimezone(UTC),
    )

    async def check():
        _main, _service, client, _ = await mounted()
        async with client:
            r = await within(
                client.post(
                    "/agent/api/people",
                    json={
                        "display_name": "Host Date Person",
                        "last_contact_date": "2026-12-21",
                        "contact_interval_days": 7,
                    },
                )
            )
            assert r.status_code == 201, r.text
            person = r.json()
            assert person["last_contact_at"] == expected_noon_utc
            assert person["last_contact_date"] == "2026-12-21"
            assert host_tz not in r.text

            r = await within(
                client.post(
                    "/agent/api/commitments",
                    json={
                        "person_id": person["id"],
                        "direction": "operator_to_person",
                        "summary": "Date-only due commitment",
                        "due_date": "2026-12-21",
                    },
                )
            )
            assert r.status_code == 201, r.text
            cmt = r.json()
            assert cmt["due_at"] == expected_noon_utc
            assert cmt["due_date"] == "2026-12-21"
            assert cmt["due_time"] == "12:00"
            assert host_tz not in r.text

            # S3 personal_manager.due() sees 2026-12-21 as commitment_due_day in host_tz.
            stages = {(s.record_id, s.stage) for s in pm.due(now_host_day)}
            assert (cmt["id"], "commitment_due_day") in stages
            # 7 days later (2026-12-28 in host_tz), contact cadence lapses on exact date.
            stages_7d = {
                (s.record_id, s.stage) for s in pm.due(now_host_day + timedelta(days=7))
            }
            assert (person["id"], "contact_lapsed") in stages_7d

            # Clearing via due_date=None assigns default review_on, and last_contact_date=None clears source.
            r = await within(
                client.patch(
                    f"/agent/api/commitments/{cmt['id']}",
                    json={"expected_version": 1, "due_date": None},
                )
            )
            assert r.status_code == 200
            assert r.json()["due_at"] is None
            assert r.json()["due_date"] is None
            assert r.json()["review_on"] is not None

            r = await within(
                client.patch(
                    f"/agent/api/people/{person['id']}",
                    json={"expected_version": 1, "last_contact_date": None},
                )
            )
            assert r.status_code == 200
            assert r.json()["last_contact_at"] is None
            assert r.json()["last_contact_date"] is None
            assert r.json()["last_contact_source"] is None

            # List and detail responses include authoritative `today` and no timezone identifier.
            listed = await within(client.get("/agent/api/people"))
            assert listed.status_code == 200
            assert pm._DATE_RE.fullmatch(listed.json()["today"])
            assert host_tz not in listed.text
            assert "/etc/localtime" not in listed.text

    asyncio.run(within(check()))


def test_http_host_calendar_dates_dst_and_validation(store, monkeypatch):
    monkeypatch.setenv("NM_TZ", "America/New_York")

    # Spring-forward (2026-03-08: 02:00 -> 03:00 EDT -04:00)
    assert pm.host_local_to_utc("2026-03-08") == "2026-03-08T16:00:00.000+00:00"
    assert (
        pm.host_local_to_utc("2026-03-08", "01:30") == "2026-03-08T06:30:00.000+00:00"
    )
    # Skipped gap 02:30 moves to first valid minute 03:00 EDT (07:00Z).
    assert (
        pm.host_local_to_utc("2026-03-08", "02:30") == "2026-03-08T07:00:00.000+00:00"
    )
    assert (
        pm.host_local_to_utc("2026-03-08", "03:30") == "2026-03-08T07:30:00.000+00:00"
    )

    # Fall-back (2026-11-01: 02:00 -> 01:00 EST -05:00)
    # Repeated wall time 01:30 uses first occurrence fold=0 (EDT -04:00 = 05:30Z).
    assert (
        pm.host_local_to_utc("2026-11-01", "01:30") == "2026-11-01T05:30:00.000+00:00"
    )
    assert pm.host_local_to_utc("2026-11-01") == "2026-11-01T17:00:00.000+00:00"

    # Cross-season summer date uses EDT (-04:00), not winter EST (-05:00).
    assert (
        pm.host_local_to_utc("2026-06-15", "09:00") == "2026-06-15T13:00:00.000+00:00"
    )

    async def check():
        _main, _service, client, _ = await mounted()
        async with client:
            person = (
                await within(
                    client.post(
                        "/agent/api/people", json={"display_name": "DST Person"}
                    )
                )
            ).json()

            # Mutually exclusive and dependent fields fail with 422 before audit.
            bad_requests = [
                (
                    "/agent/api/people",
                    {
                        "display_name": "Both",
                        "last_contact_at": "2026-12-21T17:00:00Z",
                        "last_contact_date": "2026-12-21",
                    },
                    "invalid_params",
                ),
                (
                    "/agent/api/commitments",
                    {
                        "person_id": person["id"],
                        "direction": "operator_to_person",
                        "summary": "Both due",
                        "due_at": "2026-12-21T17:00:00Z",
                        "due_date": "2026-12-21",
                    },
                    "invalid_params",
                ),
                (
                    "/agent/api/commitments",
                    {
                        "person_id": person["id"],
                        "direction": "operator_to_person",
                        "summary": "Time without date",
                        "due_time": "09:00",
                    },
                    "invalid_params",
                ),
                (
                    "/agent/api/commitments",
                    {
                        "person_id": person["id"],
                        "direction": "operator_to_person",
                        "summary": "Bad time",
                        "due_date": "2026-03-08",
                        "due_time": "25:00",
                    },
                    "invalid_date",
                ),
            ]
            for path, payload, expected_code in bad_requests:
                resp = await within(client.post(path, json=payload))
                assert (resp.status_code, resp.json()["code"]) == (422, expected_code)

            # Timed commitment across DST stores exact aware UTC timestamp.
            r = await within(
                client.post(
                    "/agent/api/commitments",
                    json={
                        "person_id": person["id"],
                        "direction": "operator_to_person",
                        "summary": "Spring forward call",
                        "due_date": "2026-03-08",
                        "due_time": "02:30",
                    },
                )
            )
            assert r.status_code == 201
            assert r.json()["due_at"] == "2026-03-08T07:00:00.000+00:00"
            assert r.json()["due_date"] == "2026-03-08"
            assert r.json()["due_time"] == "03:00"

            # MCP prepare_change still rejects HTTP-only date fields.
            with pytest.raises(pm.PersonalManagerError) as exc:
                pm.prepare_change(
                    {
                        "op": "person.create",
                        "display_name": "MCP Test",
                        "last_contact_date": "2026-12-21",
                    }
                )
            assert exc.value.code == "invalid_params"

    asyncio.run(within(check()))


def test_http_due_soon_complete_past_100_and_excludes_non_due(store, monkeypatch):
    monkeypatch.setenv("NM_TZ", "America/New_York")
    ref_now = datetime(2026, 12, 21, 17, 0, 0, tzinfo=UTC)

    # Create 105 people: first 103 non-urgent, #104 upcoming birthday, #105 lapsed cadence.
    people_ids: list[str] = []
    for idx in range(103):
        p = pm.change(
            {"op": "person.create", "display_name": f"Person {idx:03d}"},
            now=ref_now,
        )
        people_ids.append(p["id"])
    bday_person = pm.change(
        {
            "op": "person.create",
            "display_name": "Yara Birthday",
            "birthday_month": 12,
            "birthday_day": 24,
        },
        now=ref_now,
    )
    lapsed_person = pm.change(
        {
            "op": "person.create",
            "display_name": "Zoe Lapsed",
            "last_contact_at": "2026-11-01T17:00:00+00:00",
            "contact_interval_days": 30,
        },
        now=ref_now,
    )

    # Create 105 active commitments: first 103 far-future dated (appear first in list order!),
    # #104 due in 2 days, #105 undated overdue review (appears after index 100 in list order!).
    for idx in range(103):
        pm.change(
            {
                "op": "commitment.create",
                "person_id": people_ids[idx % len(people_ids)],
                "direction": "operator_to_person",
                "summary": f"Future dated item {idx:03d}",
                "due_at": "2027-06-15T17:00:00+00:00",
            },
            now=ref_now,
        )
    due_2d = pm.change(
        {
            "op": "commitment.create",
            "person_id": bday_person["id"],
            "direction": "operator_to_person",
            "summary": "Due in two days",
            "due_at": "2026-12-23T17:00:00+00:00",
        },
        now=ref_now,
    )
    overdue_review = pm.change(
        {
            "op": "commitment.create",
            "person_id": lapsed_person["id"],
            "direction": "person_to_operator",
            "summary": "Overdue review after index 100",
            "review_on": "2026-12-19",
        },
        now=ref_now,
    )

    # Confirm the overdue undated item sits past index 100 in standard page-1 commitment.list.
    page1 = pm.query({"op": "commitment.list", "limit": 100}, max_limit=100)
    assert overdue_review["id"] not in {c["id"] for c in page1["commitments"]}

    # Complete due_soon projection includes items past index 100 and excludes all 103 non-due rows.
    projected = pm.due_soon(ref_now)
    assert projected["today"] == "2026-12-21"
    assert projected["total_people"] == 105
    assert projected["total_active_commitments"] == 105
    assert [
        (a["kind"], a["person_id"], a["days_until"]) for a in projected["people_alerts"]
    ] == [
        ("cadence", lapsed_person["id"], -20),
        ("birthday", bday_person["id"], 3),
    ]
    assert [c["id"] for c in projected["commitments"]] == [
        overdue_review["id"],
        due_2d["id"],
    ]
    assert {"last_contact_date", "contact_interval_days", "aliases"}.isdisjoint(
        projected["people_alerts"][0]
    )
    assert {"source_event_id", "completed_at", "created_at"}.isdisjoint(
        projected["commitments"][0]
    )
    blob = json.dumps(projected)
    assert "Person 000" not in blob
    assert "Future dated item 000" not in blob
    assert "America/New_York" not in blob

    # HTTP GET /agent/api/people/due returns the same projection (no collision with /people/{id}).
    async def check_http():
        _main, _service, client, _ = await mounted()
        monkeypatch.setattr(
            pm,
            "_utc_now",
            lambda now=None: ref_now if now is None else now.astimezone(UTC),
        )
        async with client:
            r = await within(client.get("/agent/api/people/due"))
            assert r.status_code == 200, r.text
            assert r.json() == projected

    asyncio.run(within(check_http()))


# --- Migration from pre-feature DB and rollback compatibility -----------------


def test_migration_from_pre_feature_db_and_additive_rollback():
    async def check():
        # 1. Build a pre-feature agent.db with legacy conversations/approvals plus
        #    pre-feature main thread, watchers, and automations rows.
        legacy = await exercise_legacy(None, "before", 0)
        main = await MainThread.open()
        watchers.initialize()
        automations.initialize()
        watcher = watchers.create(
            {"name": "existing", "filter": {"source": "github"}},
            created_by="operator",
        )
        # Ensure none of the new tables exist before migration.
        before_tables = {
            r["name"] for r in rows("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert not ({"people", "commitments", "contact_identities"} & before_tables)

        # Record the two main-thread audit rows expected by the pre-slice3 rollback fixture.
        from nm_svc_agent import audit as audit_mod

        await main._db(
            lambda db: audit_mod.record(
                db,
                "pm1",
                "dispatched",
                (main.conversation_id, "s", "d"),
                tool="person.create",
                summary="Create person record (person.create)",
                revision="rev",
            ),
            write=True,
        )
        await main._db(
            lambda db: audit_mod.record(
                db,
                "pm1",
                "result",
                (main.conversation_id, "s", "d"),
                tool="person.create",
                summary="Action finished",
                revision="rev",
                result="done",
            ),
            write=True,
        )

        # 2. Migrate forward (and repeat to verify idempotency).
        pm.initialize()
        pm.initialize()

        person = pm.change(
            {"op": "person.create", "display_name": "Migrated Person"}, now=NOW
        )
        cmt = pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "Follow up after migration",
            },
            now=NOW,
        )

        # Existing pre-feature watcher and legacy rows remain intact.
        assert watchers.get(watcher["id"])["name"] == "existing"

        # 3. Additive rollback: older readers open and write agent.db cleanly,
        #    ignoring the new tables while leaving personal-manager rows intact.
        await exercise_legacy(legacy, "migrated", 1)
        fixture = Path(__file__).with_name("fixtures") / "agent_pre_slice3_reader.py"
        rollback = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", str(fixture), legacy, main.conversation_id],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert rollback.returncode == 0, rollback.stderr

        # Older startup initializers re-open the same DB cleanly without losing CRM rows.
        await MainThread.open()
        watchers.initialize()
        automations.initialize()
        assert pm.query({"op": "person.get", "id": person["id"]})["id"] == person["id"]
        assert pm.query({"op": "commitment.get", "id": cmt["id"]})["id"] == cmt["id"]

    asyncio.run(within(check()))
