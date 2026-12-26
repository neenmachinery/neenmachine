"""NM-265 S5: skills and role briefs through the zeta library seam.

Covers the library wire contract (features, exact methods and params, strict
replies), exact approval apply for skill/role create/update over web and
iMessage, pre-write refusals (secret, packaged, stale, redacted, busy,
unsupported engine), unknown-outcome reconciliation by read (never a replayed
write), exact text rollback and the confirmed web rollback with no resident
session, and metadata-only audit, activity, and logs.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import closing
from dataclasses import replace
from typing import Any, ClassVar

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nm_core.agent import FEATURES, LIBRARY_FEATURES
from nm_core.db import connect
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT
from nm_svc_agent import automations, improvement_tools, improvements
from nm_svc_agent.improvement_tools import ACTIONS
from nm_svc_agent.main_api import router
from nm_svc_agent.tools import MCP_PATH, NM_DESCRIBE, NM_WRITE, Tools
from nm_svc_agent.zeta_client import Client, Rejected, Unavailable
from nm_svc_agent.zeta_library import ZetaLibrary
from test_native_agent_imessage import setup, within
from test_native_agent_improvement_approval import (
    _seed_memory_proposal,
    _seed_running_text,
)
from test_native_agent_improvements import mcp_call
from test_native_agent_main_thread import rows
from test_native_agent_media import runner_for_writes

BEFORE = "---\nname: tidy\ndescription: keep replies short\n---\nAnswer briefly.\n"
AFTER = "---\nname: tidy\ndescription: keep replies short\n---\nAnswer briefly; show full ticket bodies.\n"
OTHER = "---\nname: tidy\ndescription: edited elsewhere\n---\nSomething else.\n"
# zeta's own secret pattern that neenmachine's detector does not catch.
ZETA_ONLY_SECRET = "sk_library_write_secret_12345"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    improvements.initialize()


def _rejected(number: int, **data):
    return Rejected({"code": number, "message": "owner private detail", "data": data})


class FakeLibrary:
    """In-memory zeta serve speaking the pinned library protocol."""

    check_hello = Client.check_hello
    KINDS: ClassVar = {"skill": "skill", "agent_profile": "role"}

    def __init__(self, *, features=(*FEATURES, *LIBRARY_FEATURES), home=None):
        self.features = features
        self.home: dict[tuple[str, str], str] = dict(home or {})
        self.packaged: set[tuple[str, str]] = set()
        self.redacted: set[tuple[str, str]] = set()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.hellos: list[tuple[str, ...]] = []
        self.faults: dict[str, list] = {}

    def writes(self):
        return [(m, p) for m, p in self.calls if m.endswith(("_write", "_delete"))]

    async def close(self):
        pass

    async def call(self, method: str, **params):
        if method == "hello":
            self.hellos.append(tuple(params["features"]))
            return {
                "protocol_version": "1.2",
                "instance_id": "fake-zeta",
                "enforce_approvals": False,
                "default_approval_mode": "allow",
                "capabilities": {"features": list(self.features)},
            }
        self.calls.append((method, params))
        family, op = method.rsplit("_", 1)
        key = (self.KINDS[family], params["name"])
        for fault in self.faults.get(method, [])[:1]:
            self.faults[method].pop(0)
            result = fault(self, key, params) if callable(fault) else fault
            if isinstance(result, BaseException):
                raise result
            if result is not None:
                return result
        if op == "read":
            return self._read(key, params["scope"])
        if op == "write":
            return self._write(key, params)
        return self._delete(key, params)

    def _read(self, key, scope):
        if key in self.home:
            text = self.home[key]
            masked = key in self.redacted
            data = {
                "name": key[1],
                "frontmatter": {},
                "body": "[secret omitted]" if masked else text,
                "source": "home",
                "editable": True,
                "redacted": masked,
            }
            if not masked:
                data["document"] = text
            return {"revision": sha(text), "data": data}
        if scope == "effective" and key in self.packaged:
            return {
                "revision": "f" * 64,
                "data": {
                    "name": key[1],
                    "frontmatter": {},
                    "body": "",
                    "source": "packaged",
                    "editable": False,
                    "redacted": False,
                },
            }
        raise _rejected(-32602, code="invalid_params", reason="resource_not_found")

    def _write(self, key, params):
        assert params["scope"] == "home"
        assert params["refuse_secrets"] is True
        document = params["mutation"]["document"]
        if ZETA_ONLY_SECRET in document:
            raise _rejected(-32602, code="secret_detected")
        if key in self.packaged and key not in self.home:
            raise _rejected(-32602, code="invalid_params", reason="packaged_read_only")
        current = self.home.get(key)
        if params.get("revision") is None:
            if current is not None:
                raise _rejected(-32009, code="stale_library_revision")
        elif current is None or sha(current) != params["revision"]:
            raise _rejected(-32009, code="stale_library_revision")
        self.home[key] = document
        return {
            "revision": sha(document),
            "data": {"name": key[1], "scope": "home", "redacted": False},
        }

    def _delete(self, key, params):
        current = self.home.get(key)
        if current is None or sha(current) != params["revision"]:
            raise _rejected(-32009, code="stale_library_revision")
        del self.home[key]
        return {"data": {"name": key[1], "scope": "home"}}


def _bind(monkeypatch, zeta):
    async def connect(path):
        return zeta

    monkeypatch.setattr(Client, "connect", connect)


def _seed(
    kind="skill",
    name="tidy",
    *,
    public_id="IMP-001",
    before=BEFORE,
    after=AFTER,
    state="pending",
):
    return _seed_memory_proposal(
        public_id=public_id,
        target_kind=kind,
        target_name=name,
        before_document=before,
        after_document=after,
        base_revision=sha(before) if before is not None else None,
        state=state,
    )


async def _call(service, action, params=None):
    validated = ACTIONS[action].prepare({} if params is None else params)
    return await runner_for_writes(service)._mutate(validated, ["h"])


def _audits(tool):
    return rows(
        "SELECT type,result,summary,actor FROM audit_events WHERE tool=? ORDER BY rowid",
        (tool,),
    )


def _home(kind, name="tidy"):
    return (kind, name)


# ---- 1. tool contract ----


def test_rollback_action_is_closed_empty_and_approve_stays_one_action():
    assert improvement_tools.ROLLBACK in ACTIONS
    assert [a for a in ACTIONS if a.startswith("improvement.approve")] == [
        "improvement.approve"
    ]
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    dispatched = []

    async def mutate(validated, headers):
        dispatched.append(validated.name)
        return {"ok": True}

    headers = tools.begin_main("c", mutate)[0]["headers"]
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)
    with TestClient(app, headers=headers) as client:
        is_err, desc = mcp_call(client, NM_DESCRIBE, {"name": "improvement.rollback"})
        assert is_err is False and desc["kind"] == "write"
        assert desc["params_schema"] == {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        }
        for forged in (
            {"proposal_id": "IMP-001"},
            {"text": "rollback IMP-001"},
            {"revision": 1},
            {"document": BEFORE},
        ):
            err, body = mcp_call(
                client, NM_WRITE, {"action": "improvement.rollback", "params": forged}
            )
            assert err is True and body["error"]["code"] == "invalid_params"
    assert dispatched == []


# ---- 2. exact apply: skill/role x create/update x web/iMessage ----


@pytest.mark.parametrize("channel", ["web", "imessage"])
@pytest.mark.parametrize(
    "kind,read,write,activation",
    [
        ("skill", "skill_read", "skill_write", "next_turn"),
        ("role", "agent_profile_read", "agent_profile_write", "future_child_runs"),
    ],
)
@pytest.mark.parametrize("operation", ["create", "update"])
def test_exact_approval_applies_home_library_item(
    monkeypatch, channel, kind, read, write, activation, operation
):
    update = operation == "update"
    zeta = FakeLibrary(home={_home(kind): BEFORE} if update else {})
    _bind(monkeypatch, zeta)
    published: list[dict] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def check():
        main, service, *_ = await setup()
        _seed(kind, before=BEFORE if update else None)
        ev = await _seed_running_text(main, "approve IMP-001 r1", channel=channel)
        res = await _call(service, "improvement.approve")
        assert res["state"] == "applied", res
        assert res["target_kind"] == kind and res["operation"] == operation
        assert res["target_revision_before"] == (sha(BEFORE) if update else None)
        assert res["target_revision_after"] == sha(AFTER)
        assert res["activation_scope"] == activation
        assert res["operator_event_id"] == ev and res["already_applied"] is False
        assert zeta.home[_home(kind)] == AFTER
        assert all(h == (*FEATURES, *LIBRARY_FEATURES) for h in zeta.hellos)
        expected_reads = [(read, {"name": "tidy", "scope": "home"})]
        if not update:
            expected_reads.append((read, {"name": "tidy", "scope": "effective"}))
        params = {
            "name": "tidy",
            "scope": "home",
            "refuse_secrets": True,
            "mutation": {"document": AFTER},
        }
        if update:
            params["revision"] = sha(BEFORE)
        assert zeta.calls == [*expected_reads, (write, params)]
        detail = improvements.get_proposal("IMP-001")
        assert detail["state"] == "applied"
        assert detail["library"] == {
            "installed_revision": sha(AFTER),
            "activation_scope": activation,
            "rollback_command": "rollback IMP-001",
            "activation": None,
        }
        assert [t["to_state"] for t in detail["transitions"]] == [
            "pending",
            "approved",
            "approved",
            "applied",
        ]
        # Duplicate exact approval: original receipt, zero engine calls.
        before_calls = len(zeta.calls)
        await main.transition(ev, "completed", "completed")
        await _seed_running_text(main, "approve IMP-001 r1", msg_id="ev-2")
        again = await _call(service, "improvement.approve")
        assert again["already_applied"] is True
        assert again["transition_id"] == res["transition_id"]
        assert len(zeta.calls) == before_calls
        assert [p["kind"] for p in published] == ["improvement_applied"]
        assert published[0]["extra"]["target_revision"] == sha(AFTER)
        for text in (repr(published), repr(_audits("improvement.approve")), repr(res)):
            assert "Answer briefly" not in text and "full ticket" not in text

    asyncio.run(within(check()))


# ---- 3. pre-write refusals: nothing written, no partial transition ----


def _approve_once(monkeypatch, zeta, *, kind="skill", before=BEFORE, after=AFTER):
    _bind(monkeypatch, zeta)
    published: list[dict] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def run():
        main, service, *_ = await setup()
        _seed(kind, before=before, after=after)
        await _seed_running_text(main, "approve IMP-001 r1")
        res = await _call(service, "improvement.approve")
        return res, improvements.get_proposal("IMP-001"), published

    return asyncio.run(within(run()))


def test_zeta_secret_refusal_is_a_deterministic_pre_write_refusal(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    secret_after = AFTER + f"token {ZETA_ONLY_SECRET}\n"
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    res, detail, published = _approve_once(monkeypatch, zeta, after=secret_after)
    assert res["error"] == "secret_detected"
    assert zeta.home[_home("skill")] == BEFORE
    assert detail["state"] == "failed"
    assert detail["transitions"][-1]["result"] == "failed"
    assert [w[1]["refuse_secrets"] for w in zeta.writes()] == [True]
    for text in (
        repr(res),
        repr(published),
        repr(_audits("improvement.approve")),
        caplog.text,
        repr(detail["transitions"]),
    ):
        assert ZETA_ONLY_SECRET not in text
        assert "Answer briefly" not in text


@pytest.mark.parametrize(
    "features",
    [
        (*FEATURES, "library_read_v1", "library_write_v1"),
        (*FEATURES, "library_read_v1", "refuse_secrets_v1"),
    ],
)
def test_engine_without_secret_refusal_or_writes_refuses_with_zero_mutation(
    monkeypatch, features
):
    zeta = FakeLibrary(features=features, home={_home("skill"): BEFORE})
    res, detail, _ = _approve_once(monkeypatch, zeta)
    assert res["error"] == "library_unsupported"
    assert zeta.calls == [] and zeta.home[_home("skill")] == BEFORE
    assert detail["state"] == "blocked"
    assert detail["transitions"][-1]["result"] == "failed"


@pytest.mark.parametrize("kind", ["skill", "built_in_role"])
def test_packaged_only_name_is_refused_before_any_write(monkeypatch, kind):
    zeta = FakeLibrary()
    if kind == "built_in_role":
        # A built-in agent profile: no file, and no round-trip flags to rely on.
        def built_in(zeta, key, params):
            if params["scope"] != "effective":
                return None
            reply = zeta._read(key, "effective")
            del reply["data"]["editable"], reply["data"]["redacted"]
            return reply

        zeta.faults["agent_profile_read"] = [None, built_in]
    target = "role" if kind == "built_in_role" else "skill"
    zeta.packaged.add(_home(target))
    res, detail, _ = _approve_once(monkeypatch, zeta, kind=target, before=None)
    assert res["error"] == "packaged_read_only"
    assert zeta.writes() == [] and detail["state"] == "failed"


@pytest.mark.parametrize("live", ["changed", "missing", "exists_for_create"])
def test_stale_target_returns_needs_revision_without_writing(monkeypatch, live):
    home = {
        "changed": {_home("skill"): OTHER},
        "missing": {},
        "exists_for_create": {_home("skill"): OTHER},
    }[live]
    zeta = FakeLibrary(home=home)
    res, detail, _ = _approve_once(
        monkeypatch, zeta, before=None if live == "exists_for_create" else BEFORE
    )
    assert res["error"] == "conflict"
    assert zeta.writes() == [] and detail["state"] == "needs_revision"


def test_redacted_live_target_is_refused_as_not_round_trip(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    zeta.redacted.add(_home("skill"))
    res, detail, _ = _approve_once(monkeypatch, zeta)
    assert res["error"] == "not_round_trip"
    assert zeta.writes() == [] and detail["state"] == "failed"


@pytest.mark.parametrize(
    "field,value",
    [
        ("target_name", "../escape"),
        ("target_name", "a/b"),
        ("base_revision", "9" * 64),
    ],
)
def test_invalid_stored_library_target_fails_with_zero_engine_calls(
    monkeypatch, field, value
):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        fields = {
            "public_id": "IMP-001",
            "target_kind": "skill",
            "target_name": "tidy",
            "before_document": BEFORE,
            "after_document": AFTER,
            "base_revision": sha(BEFORE),
        }
        _seed_memory_proposal(**{**fields, field: value})
        await _seed_running_text(main, "approve IMP-001 r1")
        res = await _call(service, "improvement.approve")
        assert res["error"] == "invalid_library_target"
        assert zeta.calls == []
        assert improvements.get_proposal("IMP-001")["state"] == "failed"

    asyncio.run(within(run()))


def test_same_revision_with_other_bytes_is_stale_and_unwritten(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})

    def other_bytes(zeta, key, params):
        reply = zeta._read(key, params["scope"])
        reply["data"]["document"] = OTHER
        return reply

    zeta.faults["skill_read"] = [other_bytes]
    res, detail, _ = _approve_once(monkeypatch, zeta)
    assert res["error"] == "conflict"
    assert zeta.writes() == [] and detail["state"] == "needs_revision"


def test_home_read_reporting_another_source_blocks_before_any_write(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})

    def packaged_source(zeta, key, params):
        reply = zeta._read(key, params["scope"])
        reply["data"]["source"] = "project"
        return reply

    zeta.faults["skill_read"] = [packaged_source]
    res, detail, _ = _approve_once(monkeypatch, zeta)
    assert res["error"] == "library_unavailable"
    assert zeta.writes() == [] and detail["state"] == "blocked"


def test_tampered_content_hash_fails_with_zero_engine_calls(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_memory_proposal(
            public_id="IMP-001",
            target_kind="skill",
            target_name="tidy",
            before_document=BEFORE,
            after_document=AFTER,
            base_revision=sha(BEFORE),
            content_hash="0" * 64,
        )
        await _seed_running_text(main, "approve IMP-001 r1")
        res = await _call(service, "improvement.approve")
        assert res["error"] == "content_hash_mismatch"
        assert zeta.calls == []
        assert improvements.get_proposal("IMP-001")["state"] == "failed"

    asyncio.run(within(run()))


def test_busy_write_blocks_then_fresh_exact_approval_applies_once(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    zeta.faults["skill_write"] = [_rejected(-32004, code="operation_busy")]
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed("skill")
        ev1 = await _seed_running_text(main, "approve IMP-001 r1")
        first = await _call(service, "improvement.approve")
        assert first["error"] == "library_busy"
        assert improvements.get_proposal("IMP-001")["state"] == "blocked"
        # The same event cannot retry.
        assert (await _call(service, "improvement.approve"))["error"] == "invalid_state"
        await main.transition(ev1, "completed", "completed")
        await _seed_running_text(main, "approve IMP-001 r1", msg_id="ev-2")
        second = await _call(service, "improvement.approve")
        assert second["state"] == "applied"
        assert len(zeta.writes()) == 2 and zeta.home[_home("skill")] == AFTER

    asyncio.run(within(run()))


# ---- 4. unknown outcomes: settled by a read, never a replayed write ----


def _write_then(error):
    def fault(zeta, key, params):
        zeta._write(key, params)
        return error

    return fault


@pytest.mark.parametrize(
    "fault,state,code",
    [
        # Written, then the reply is lost: the read proves it.
        (_write_then(_rejected(-32000)), "applied", None),
        (_write_then({"revision": "bad", "data": {}}), "applied", None),
        # Not written, unexpected failure: the read proves no effect.
        (_rejected(-32000), "blocked", "not_applied"),
        # A success reply whose revision is not the hash of the approved bytes.
        (
            {
                "revision": "1" * 64,
                "data": {"name": "tidy", "scope": "home", "redacted": False},
            },
            "blocked",
            "not_applied",
        ),
        # A third revision: stays unknown.
        (
            lambda zeta, key, params: (
                zeta.home.__setitem__(key, OTHER) or _rejected(-32000)
            ),
            "blocked",
            "outcome_unknown",
        ),
    ],
)
def test_unknown_write_reply_is_reconciled_by_one_read(monkeypatch, fault, state, code):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    zeta.faults["skill_write"] = [fault]
    res, detail, _ = _approve_once(monkeypatch, zeta)
    assert detail["state"] == state
    assert len(zeta.writes()) == 1
    assert zeta.calls[-1] == ("skill_read", {"name": "tidy", "scope": "home"})
    if code is None:
        assert res["state"] == "applied"
        assert res["target_revision_after"] == sha(AFTER)
    else:
        assert res["error"] == code
        result = "unknown" if code == "outcome_unknown" else "failed"
        assert detail["transitions"][-1]["result"] == result


def test_cancelled_write_is_settled_on_fresh_approval_without_a_second_write(
    monkeypatch,
):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    zeta.faults["skill_write"] = [_write_then(asyncio.CancelledError())]
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed("skill")
        ev1 = await _seed_running_text(main, "approve IMP-001 r1")
        with pytest.raises(asyncio.CancelledError):
            await _call(service, "improvement.approve")
        assert improvements.get_proposal("IMP-001")["state"] == "approved"
        assert _audits("improvement.approve")[-1]["result"] == "unknown"
        # While the first event still runs, nothing settles or writes.
        assert (await _call(service, "improvement.approve"))["error"] == (
            "outcome_unknown"
        )
        await main.transition(ev1, "failed", "interrupted")
        await _seed_running_text(main, "approve IMP-001 r1", msg_id="ev-2")
        res = await _call(service, "improvement.approve")
        assert res["state"] == "applied"
        assert len(zeta.writes()) == 1

    asyncio.run(within(run()))


def test_unknown_with_no_effect_then_fresh_approval_retries_once(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    zeta.faults["skill_write"] = [asyncio.CancelledError()]
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed("skill")
        ev1 = await _seed_running_text(main, "approve IMP-001 r1")
        with pytest.raises(asyncio.CancelledError):
            await _call(service, "improvement.approve")
        await main.transition(ev1, "failed", "interrupted")
        ev2 = await _seed_running_text(main, "approve IMP-001 r1", msg_id="ev-2")
        settled = await _call(service, "improvement.approve")
        assert settled["error"] == "not_applied"
        assert improvements.get_proposal("IMP-001")["state"] == "blocked"
        assert len(zeta.writes()) == 1
        await main.transition(ev2, "completed", "completed")
        await _seed_running_text(main, "approve IMP-001 r1", msg_id="ev-3")
        res = await _call(service, "improvement.approve")
        assert res["state"] == "applied" and len(zeta.writes()) == 2

    asyncio.run(within(run()))


# ---- 5. rollback ----


async def _applied(main, service, kind="skill", *, before=BEFORE):
    _seed(kind, before=before)
    ev = await _seed_running_text(main, "approve IMP-001 r1")
    assert (await _call(service, "improvement.approve"))["state"] == "applied"
    await main.transition(ev, "completed", "completed")


@pytest.mark.parametrize("kind", ["skill", "role"])
@pytest.mark.parametrize("operation", ["update", "create"])
def test_exact_text_rollback_restores_exact_before_state(monkeypatch, kind, operation):
    update = operation == "update"
    zeta = FakeLibrary(home={_home(kind): BEFORE} if update else {})
    _bind(monkeypatch, zeta)
    published: list[dict] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)
    family = "skill" if kind == "skill" else "agent_profile"

    async def run():
        main, service, *_ = await setup()
        await _applied(main, service, kind, before=BEFORE if update else None)
        ev = await _seed_running_text(main, "  Rollback imp-001\n", msg_id="rb-1")
        res = await _call(service, "improvement.rollback")
        assert res["state"] == "rolled_back", res
        assert res["operation"] == ("restore" if update else "delete")
        assert res["target_revision_before"] == sha(AFTER)
        assert res["target_revision_after"] == (sha(BEFORE) if update else None)
        assert res["operator_event_id"] == ev
        if update:
            assert zeta.home[_home(kind)] == BEFORE
            assert zeta.writes()[-1] == (
                f"{family}_write",
                {
                    "name": "tidy",
                    "scope": "home",
                    "refuse_secrets": True,
                    "mutation": {"document": BEFORE},
                    "revision": sha(AFTER),
                },
            )
        else:
            assert _home(kind) not in zeta.home
            assert zeta.writes()[-1] == (
                f"{family}_delete",
                {"name": "tidy", "scope": "home", "revision": sha(AFTER)},
            )
        detail = improvements.get_proposal("IMP-001")
        assert detail["state"] == "rolled_back"
        applied_id = next(
            t["id"]
            for t in detail["transitions"]
            if t["to_state"] == "applied" and t["from_state"] == "approved"
        )
        assert detail["transitions"][-1]["rollback_of_id"] == applied_id
        assert published[-1]["kind"] == "improvement_rolled_back"
        # Duplicate: original receipt, zero engine calls.
        calls = len(zeta.calls)
        await main.transition(ev, "completed", "completed")
        await _seed_running_text(main, "rollback IMP-001", msg_id="rb-2")
        again = await _call(service, "improvement.rollback")
        assert again["already_rolled_back"] is True
        assert again["transition_id"] == res["transition_id"]
        assert len(zeta.calls) == calls

    asyncio.run(within(run()))


def test_rollback_with_changed_installed_revision_makes_no_write(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        await _applied(main, service)
        zeta.home[_home("skill")] = OTHER
        writes = len(zeta.writes())
        await _seed_running_text(main, "rollback IMP-001", msg_id="rb-1")
        res = await _call(service, "improvement.rollback")
        assert res["error"] == "conflict"
        assert len(zeta.writes()) == writes and zeta.home[_home("skill")] == OTHER
        assert improvements.get_proposal("IMP-001")["state"] == "applied"
        assert _audits("improvement.rollback")[-1]["result"] == "stale"

    asyncio.run(within(run()))


def test_library_facts_come_from_the_apply_row_outside_the_history_window(
    monkeypatch,
):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        await _applied(main, service)

    asyncio.run(within(run()))
    # Push the apply row out of the newest-50 display window with refused
    # rollbacks that keep the proposal applied.
    with closing(connect("agent")) as db, db:
        db.executemany(
            """INSERT INTO improvement_transitions
               (proposal_id, proposal_revision, actor, from_state, to_state,
                result, created_at)
               SELECT proposal_id, proposal_revision, 'operator', 'applied',
                      'applied', 'failed', created_at
               FROM improvement_transitions WHERE to_state = 'applied' LIMIT 1""",
            [()] * (improvements.MAX_TRANSITION_ITEMS + 5),
        )
    detail = improvements.get_proposal("IMP-001")
    assert detail["transitions_truncated"] is True
    assert all(t["result"] == "failed" for t in detail["transitions"])
    assert detail["library"] == {
        "installed_revision": sha(AFTER),
        "activation_scope": "next_turn",
        "rollback_command": "rollback IMP-001",
        "activation": None,
    }


def _engine_down(monkeypatch):
    async def connect(path):
        raise Unavailable("down")

    monkeypatch.setattr(Client, "connect", connect)


@pytest.mark.parametrize(
    "fault,code",
    [("down", "library_unavailable"), ("unsupported", "library_unsupported")],
)
def test_rollback_with_unreadable_library_is_retryable_not_conflict(
    monkeypatch, fault, code
):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        await _applied(main, service)
        writes = len(zeta.writes())
        if fault == "down":
            _engine_down(monkeypatch)
        else:
            zeta.features = FEATURES
        await _seed_running_text(main, "rollback IMP-001", msg_id="rb-1")
        res = await _call(service, "improvement.rollback")
        assert res["error"] == code, res
        assert len(zeta.writes()) == writes and zeta.home[_home("skill")] == AFTER
        detail = improvements.get_proposal("IMP-001")
        assert detail["state"] == "applied"
        assert detail["transitions"][-1]["to_state"] == "applied"
        assert _audits("improvement.rollback")[-1]["result"] == "failed"

    asyncio.run(within(run()))


@pytest.mark.parametrize(
    "text,channel,code",
    [
        ("rollback IMP-001 please", "web", "rollback_text_mismatch"),
        ("approve IMP-001 r1", "web", "rollback_text_mismatch"),
        ("rollback IMP-001", "host", "not_operator_event"),
    ],
)
def test_rollback_authority_near_misses_change_nothing(
    monkeypatch, text, channel, code
):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        await _applied(main, service)
        calls = len(zeta.calls)
        if channel == "host":
            ev = await _seed_running_text(main, text, msg_id="rb-1")
            with closing(connect("agent")) as db, db:
                db.execute(
                    "UPDATE main_thread_events SET channel=? WHERE id=?", (channel, ev)
                )
        else:
            await _seed_running_text(main, text, msg_id="rb-1")
        res = await _call(service, "improvement.rollback")
        assert res["error"] == code
        assert len(zeta.calls) == calls
        assert improvements.get_proposal("IMP-001")["state"] == "applied"

    asyncio.run(within(run()))


def test_memory_proposals_are_not_rolled_back_here(monkeypatch):
    zeta = FakeLibrary()
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_memory_proposal(public_id="IMP-001", state="applied")
        await _seed_running_text(main, "rollback IMP-001")
        res = await _call(service, "improvement.rollback")
        assert res["error"] == "unsupported_target_kind"
        assert zeta.calls == []

    asyncio.run(within(run()))


@pytest.mark.parametrize(
    "fault,state,code",
    [
        (_write_then(_rejected(-32000)), "rolled_back", None),
        (_rejected(-32000), "applied", "not_rolled_back"),
        (
            lambda zeta, key, params: (
                zeta.home.__setitem__(key, OTHER) or _rejected(-32000)
            ),
            "applied",
            "outcome_unknown",
        ),
    ],
)
def test_unknown_rollback_is_reconciled_by_one_read(monkeypatch, fault, state, code):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        await _applied(main, service)
        zeta.faults["skill_write"] = [fault]
        rb1 = await _seed_running_text(main, "rollback IMP-001", msg_id="rb-1")
        res = await _call(service, "improvement.rollback")
        assert improvements.get_proposal("IMP-001")["state"] == state
        assert zeta.calls[-1] == ("skill_read", {"name": "tidy", "scope": "home"})
        assert len(zeta.writes()) == 2  # apply + one rollback write
        if code is None:
            assert res["state"] == "rolled_back"
            return
        assert res["error"] == code
        # A later rollback reads first and never replays an unknown write.
        await main.transition(rb1, "completed", "completed")
        await _seed_running_text(main, "rollback IMP-001", msg_id="rb-2")
        again = await _call(service, "improvement.rollback")
        if code == "outcome_unknown":
            assert again["error"] == "outcome_unknown"
            assert len(zeta.writes()) == 2
        else:
            assert again["state"] == "rolled_back"
            assert len(zeta.writes()) == 3

    asyncio.run(within(run()))


# ---- 6. confirmed web rollback with no resident session ----


def _web_app(service):
    app = FastAPI()
    app.include_router(router)
    app.state.main_thread = service
    app.state.library = ZetaLibrary("/nonexistent/zeta.sock")
    return app


def test_confirmed_web_rollback_works_without_a_resident_session(monkeypatch):
    zeta = FakeLibrary(home={_home("role"): BEFORE})
    _bind(monkeypatch, zeta)
    published: list[dict] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def prepare():
        main, service, *_ = await setup()
        await _applied(main, service, "role")
        # No resident binding: the runner has no live client.
        service.runner._client = None
        return service

    service = asyncio.run(within(prepare()))
    url = "/agent/api/improvements/proposals/IMP-001/rollback"
    with TestClient(_web_app(service)) as client:
        for body in (
            {"revision": 1, "confirm": False},
            {"revision": 1},
            {"revision": 1, "confirm": True, "operator": "x"},
        ):
            assert client.post(url, json=body).status_code == 422
        stale = client.post(url, json={"revision": 2, "confirm": True})
        assert stale.status_code == 409 and stale.json()["code"] == "stale_revision"
        assert zeta.home[_home("role")] == AFTER
        ok = client.post(url, json={"revision": 1, "confirm": True})
        assert ok.status_code == 200, ok.text
        receipt = ok.json()
        assert receipt["state"] == "rolled_back"
        assert receipt["operator_event_id"] is None
        assert zeta.home[_home("role")] == BEFORE
        again = client.post(url, json={"revision": 1, "confirm": True})
        assert again.json()["already_rolled_back"] is True
    audits = _audits("improvement.rollback")
    assert {a["actor"] for a in audits} == {"operator"}
    assert [a["type"] for a in audits[-2:]] == ["dispatched", "result"]
    assert audits[-2]["summary"] == "Roll back improvement proposal (operator)"
    for text in (repr(audits), repr(published), repr(receipt)):
        assert "Answer briefly" not in text
    assert published[-1]["kind"] == "improvement_rolled_back"


def test_web_rollback_refuses_with_zero_writes_when_installed_changed(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def prepare():
        main, service, *_ = await setup()
        await _applied(main, service)
        return service

    service = asyncio.run(within(prepare()))
    zeta.home[_home("skill")] = OTHER
    writes = len(zeta.writes())
    with TestClient(_web_app(service)) as client:
        res = client.post(
            "/agent/api/improvements/proposals/IMP-001/rollback",
            json={"revision": 1, "confirm": True},
        )
    assert res.status_code == 409 and res.json()["code"] == "conflict"
    assert len(zeta.writes()) == writes
    assert improvements.get_proposal("IMP-001")["state"] == "applied"


def test_web_rollback_with_engine_down_is_503_retryable_not_conflict(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def prepare():
        main, service, *_ = await setup()
        await _applied(main, service)
        return service

    service = asyncio.run(within(prepare()))
    writes = len(zeta.writes())
    _engine_down(monkeypatch)
    with TestClient(_web_app(service)) as client:
        res = client.post(
            "/agent/api/improvements/proposals/IMP-001/rollback",
            json={"revision": 1, "confirm": True},
        )
    assert res.status_code == 503, res.text
    assert res.json()["code"] == "library_unavailable"
    assert res.json()["retryable"] is True
    assert len(zeta.writes()) == writes and zeta.home[_home("skill")] == AFTER
    assert improvements.get_proposal("IMP-001")["state"] == "applied"


# ---- 7. adapter reply validation ----


@pytest.mark.parametrize(
    "reply",
    [
        {
            "revision": sha(AFTER),
            "data": {"name": "other", "scope": "home", "redacted": False},
        },
        {
            "revision": sha(AFTER),
            "data": {"name": "tidy", "scope": "project", "redacted": False},
        },
        {
            "revision": sha(AFTER),
            "data": {"name": "tidy", "scope": "home", "redacted": True},
        },
    ],
)
def test_write_reply_naming_another_item_or_redacted_store_is_never_applied(
    monkeypatch, reply
):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    zeta.faults["skill_write"] = [reply]
    res, detail, _ = _approve_once(monkeypatch, zeta)
    assert detail["state"] != "applied"
    assert "state" not in res or res["state"] != "applied"


def test_finish_refuses_applied_without_the_hash_of_the_approved_bytes(monkeypatch):
    zeta = FakeLibrary(home={_home("skill"): BEFORE})
    _bind(monkeypatch, zeta)

    async def run():
        main, _service, *_ = await setup()
        _seed("skill")
        await _seed_running_text(main, "approve IMP-001 r1")
        claim = improvements.begin_approval(await main.active()).claim
        claim = improvements.mark_write_started(claim)
        for revision in (sha(BEFORE), "1" * 64, None):
            with pytest.raises(improvements.ImprovementError):
                improvements.finish_approval(
                    claim,
                    outcome="applied",
                    result="done",
                    target_revision_after=revision,
                )
        assert improvements.get_proposal("IMP-001")["state"] == "approved"
        ok, _ = improvements.finish_approval(
            claim, outcome="applied", result="done", target_revision_after=sha(AFTER)
        )
        assert ok["state"] == "applied"
        assert replace(claim).plan.after_revision == sha(AFTER)

    asyncio.run(within(run()))
