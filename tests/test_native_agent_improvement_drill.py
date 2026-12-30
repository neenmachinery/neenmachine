"""NM-265 S8: the rollback drill, end to end through public interfaces.

One drill per target, with fakes for zeta serve only: an operator correction
(`improvement.record`) -> a review batch (`improvement.propose`) -> the exact
approval text (`improvement.approve`) -> the zeta write -> the rollback
(`rollback IMP-<id>` for skill, role brief, and learned prompt; the memory
view's own `undo` for memory). Then the two recovery drills: a restart between
the zeta write and its result settles by a read and never writes twice, and an
older `agent.db` restored from backup against a newer zeta resource refuses to
replay the approval or the rollback with zero writes. Last, the code target
with fakes for zeta and read-only GitHub: live gate, red CI, moved head, failed
reviewer, operator merge, and a refused `rollback IMP-` (a revert is a PR).

Single steps are proven in the slice files; this file proves they chain.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing

import httpx2
import pytest
import test_native_agent_code_flow as cf
from fastapi import FastAPI
from nm_core.db import connect
from nm_svc_agent import code_flow, improvements, message_tool
from nm_svc_agent.main_api import router
from nm_svc_agent.memory import Memory
from nm_svc_agent.zeta_client import Client
from test_native_agent_imessage import setup, within
from test_native_agent_improvement_approval import (
    REV_1,
    StatefulFakeZeta,
    _seed_running_text,
)
from test_native_agent_improvement_library import (
    AFTER,
    BEFORE,
    FakeLibrary,
    _call,
    _write_then,
    sha,
)
from test_native_agent_improvement_prompt import FakeHome
from test_native_agent_improvements import call_propose, call_record, draft
from test_native_agent_main_thread import rows
from test_native_agent_media import runner_for_writes

PROMPT_BEFORE = "- Keep replies short.\n"
PROMPT_AFTER = "- Keep replies short.\n- Show full ticket bodies.\n"
MEMORY_FACT = "Show the full ticket body; never collapse sections."
CORRECTION = "SENTINEL-CORRECTION-TEXT you collapsed the ticket again"


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    improvements.initialize()


class UndoableMemory(StatefulFakeZeta):
    """The memory fake plus zeta's `undo` of one logged add."""

    async def call(self, method, **params):
        mutation = params.get("mutation") or {}
        if method != "project_memory_update" or mutation.get("op") != "undo":
            return await super().call(method, **params)
        self.calls.append((method, params))
        assert params["revision"] == self.revision
        version = self.versions[mutation["target"]]
        assert [op["type"] for op in version["operations"]] == ["add"]
        for entry in version["after_entries"]:
            del self.entries[entry["id"]]
        self.revision = self._next_revision()
        return {"revision": self.revision, "data": {"format": 2}}


class Target:
    """How one target kind is drafted, written, observed, and rolled back."""

    def __init__(self, kind, name, before, after, base, zeta, installed):
        self.kind = kind
        self.name = name
        self.before = before
        self.after = after
        self.base = base
        self.zeta = zeta
        self.installed = installed  # () -> the resource as zeta holds it

    def writes(self):
        if self.zeta is None:  # code: no zeta resource; the worker opens a PR
            return []
        if isinstance(self.zeta, StatefulFakeZeta):
            return list(self.zeta.updates)
        return self.zeta.writes()


def target(kind):
    if kind == "memory":
        zeta = UndoableMemory(revision=REV_1)
        return Target(
            "memory",
            "preferences",
            None,
            MEMORY_FACT,
            REV_1,
            zeta,
            lambda: sorted(e["body"] for e in zeta.entries.values()),
        )
    if kind == "prompt":
        zeta = FakeHome(PROMPT_BEFORE)
        return Target(
            "prompt",
            improvements.PROMPT_TARGET,
            PROMPT_BEFORE,
            PROMPT_AFTER,
            sha(PROMPT_BEFORE),
            zeta,
            lambda: zeta.learned,
        )
    zeta = FakeLibrary(home={(kind, "tidy"): BEFORE})
    return Target(
        kind,
        "tidy",
        BEFORE,
        AFTER,
        sha(BEFORE),
        zeta,
        lambda: zeta.home.get((kind, "tidy")),
    )


def _bind(monkeypatch, zeta):
    async def connect_fake(path):
        return zeta

    monkeypatch.setattr(Client, "connect", connect_fake)


async def _turn(main, text, msg_id):
    """One operator web turn, left running for the tool call that follows."""
    if (active := await main.active()) is not None:
        await main.transition(active.id, "completed", "completed")
    return await _seed_running_text(main, text, msg_id=msg_id)


async def _correct_and_batch(main, service, t):
    """correction -> on-demand review -> one pending proposal; its command."""
    await _turn(main, CORRECTION, "corr-1")
    corr = await call_record(
        service, area=t.kind, class_key=f"drill.{t.kind}", severity="high"
    )
    assert corr.get("state") == "pending", corr
    await _turn(main, "review my corrections now", "review-1")
    batch = await call_propose(
        service,
        [
            draft(
                [corr["id"]],
                target_kind=t.kind,
                target_name=t.name,
                before_document=t.before,
                after_document=t.after,
                base_revision=t.base,
            )
        ],
    )
    assert batch["created"] is True, batch
    # The review turn delivers the stored digest, the only text it may send.
    sent = await runner_for_writes(service)._mutate(
        message_tool.prepare({"text": batch["message_text"]}), ["h"]
    )
    assert "error" not in sent, sent
    [item] = batch["items"]
    assert item["state"] == "pending"
    assert t.writes() == []  # a batch is inert
    return item["proposal_id"], item["approval_command"]


async def _approve(main, service, command, msg_id="approve-1"):
    await _turn(main, command, msg_id)
    return await _call(service, "improvement.approve")


async def _rollback(main, service, proposal_id, msg_id="rollback-1"):
    await _turn(main, f"rollback {proposal_id}", msg_id)
    return await _call(service, "improvement.rollback")


def _memory_api(service):
    app = FastAPI()
    app.include_router(router)
    app.state.memory = Memory(None, service.runner)
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    )


def _assert_private(*texts):
    """Correction and document text stay in agent.db: never in audit rows."""
    audit = " ".join(
        str(r["summary"]) for r in rows("SELECT summary FROM audit_events")
    )
    for text in texts:
        assert text not in audit


# ---- 1. correction -> batch -> exact approval -> apply -> rollback ----------


@pytest.mark.parametrize("kind", ["memory", "skill", "role", "prompt"])
def test_drill_correction_to_rollback_restores_each_target(monkeypatch, kind):
    t = target(kind)
    _bind(monkeypatch, t.zeta)
    original = t.installed()

    async def run():
        main, service, *_ = await setup()
        proposal_id, command = await _correct_and_batch(main, service, t)
        assert command == f"approve {proposal_id} r1"

        applied = await _approve(main, service, command)
        assert applied.get("state") == "applied", applied
        assert len(t.writes()) == 1
        detail = improvements.get_proposal(proposal_id)
        assert detail["state"] == "applied"
        assert [e["state"] for e in detail["evidence"]] == ["resolved"]
        assert t.installed() != original

        if kind == "memory":
            # Memory has no `rollback IMP-`: the apply receipt names the entry,
            # and the memory view undoes the version that added it.
            refused = await _rollback(main, service, proposal_id)
            assert refused["error"] == "unsupported_target_kind"
            assert t.installed() == [MEMORY_FACT]
            async with _memory_api(service) as client:
                entry = await client.get(
                    f"/agent/api/memory/entries/{applied['memory_id']}"
                )
                assert entry.status_code == 200, entry.text
                [version] = entry.json()["versions"]
                overview = await client.get("/agent/api/memory")
                revision = overview.json()["revision"]
                undo = await client.post(
                    "/agent/api/memory/changes",
                    json={
                        "op": "undo",
                        "revision": revision,
                        "target": version["version"],
                    },
                )
                assert undo.status_code == 200, undo.text
        else:
            rolled = await _rollback(main, service, proposal_id)
            assert rolled["state"] == "rolled_back", rolled
            assert improvements.get_proposal(proposal_id)["state"] == "rolled_back"
            assert len(t.writes()) == 2
        assert t.installed() == original
        _assert_private(CORRECTION, t.after)

    asyncio.run(within(run()))


# ---- 2. restart between dispatch and result ---------------------------------


@pytest.mark.parametrize("kind", ["skill", "role", "prompt"])
def test_drill_restart_after_the_write_settles_by_read_never_a_second_write(
    monkeypatch, kind
):
    t = target(kind)
    _bind(monkeypatch, t.zeta)
    if kind == "prompt":
        written = t.zeta.call

        async def call(method, **params):  # the write lands, the reply is lost
            if method == "home_instruction_write":
                await written(method, **params)
                raise asyncio.CancelledError
            return await written(method, **params)

        t.zeta.call = call
    else:
        family = "skill" if kind == "skill" else "agent_profile"
        t.zeta.faults[f"{family}_write"] = [_write_then(asyncio.CancelledError())]

    async def run():
        main, service, *_ = await setup()
        proposal_id, command = await _correct_and_batch(main, service, t)
        with pytest.raises(asyncio.CancelledError):
            await _approve(main, service, command)
        assert improvements.get_proposal(proposal_id)["state"] == "approved"
        assert len(t.writes()) == 1

        # The process dies here; a restart interrupts the running event.
        improvements.initialize()
        main, service, *_ = await setup()
        assert improvements.get_proposal(proposal_id)["state"] == "approved"
        settled = await _approve(main, service, command, msg_id="approve-2")
        assert settled["state"] == "applied", settled
        assert len(t.writes()) == 1  # settled by a read, not replayed
        assert t.installed() == (PROMPT_AFTER if kind == "prompt" else AFTER)

    asyncio.run(within(run()))


def test_drill_restart_after_a_memory_write_stays_unknown_and_never_replays(
    monkeypatch,
):
    t = target("memory")
    _bind(monkeypatch, t.zeta)
    added = t.zeta.call

    async def call(method, **params):
        reply = await added(method, **params)
        if method == "project_memory_update":
            raise asyncio.CancelledError  # the add landed, the reply is lost
        return reply

    t.zeta.call = call

    async def run():
        main, service, *_ = await setup()
        proposal_id, command = await _correct_and_batch(main, service, t)
        with pytest.raises(asyncio.CancelledError):
            await _approve(main, service, command)
        improvements.initialize()
        main, service, *_ = await setup()
        again = await _approve(main, service, command, msg_id="approve-2")
        # A memory add has no exact read to prove it: the outcome stays
        # unknown for the operator to check in the memory view.
        assert again["error"] == "outcome_unknown", again
        assert improvements.get_proposal(proposal_id)["state"] == "approved"
        assert len(t.writes()) == 1
        assert t.installed() == [MEMORY_FACT]

    asyncio.run(within(run()))


# ---- 3. an older agent.db restored against a newer zeta resource ------------


def _snapshot(path):
    with closing(connect("agent")) as live, closing(sqlite3.connect(path)) as copy:
        live.backup(copy)


def _restore(path):
    with closing(sqlite3.connect(path)) as copy, closing(connect("agent")) as live:
        copy.backup(live)
    improvements.initialize()


@pytest.mark.parametrize("kind", ["memory", "skill", "role", "prompt"])
def test_drill_restored_older_db_refuses_to_replay_an_approval(
    monkeypatch, tmp_path, kind
):
    t = target(kind)
    _bind(monkeypatch, t.zeta)
    backup = tmp_path / "pending.db"

    async def run():
        main, service, *_ = await setup()
        proposal_id, command = await _correct_and_batch(main, service, t)
        _snapshot(backup)  # the nightly backup, taken while still pending
        assert (await _approve(main, service, command))["state"] == "applied"
        installed = t.installed()

        _restore(backup)
        main, service, *_ = await setup()
        assert improvements.get_proposal(proposal_id)["state"] == "pending"
        replay = await _approve(main, service, command, msg_id="approve-2")
        assert replay["error"] == "conflict", replay
        assert improvements.get_proposal(proposal_id)["state"] == "needs_revision"
        assert len(t.writes()) == 1
        assert t.installed() == installed

    asyncio.run(within(run()))


@pytest.mark.parametrize("kind", ["skill", "role", "prompt"])
def test_drill_restored_older_db_refuses_to_replay_a_rollback(
    monkeypatch, tmp_path, kind
):
    t = target(kind)
    _bind(monkeypatch, t.zeta)
    backup = tmp_path / "applied.db"

    async def run():
        main, service, *_ = await setup()
        proposal_id, command = await _correct_and_batch(main, service, t)
        assert (await _approve(main, service, command))["state"] == "applied"
        _snapshot(backup)
        assert (await _rollback(main, service, proposal_id))["state"] == "rolled_back"
        installed = t.installed()
        assert installed == (PROMPT_BEFORE if kind == "prompt" else BEFORE)

        _restore(backup)
        main, service, *_ = await setup()
        assert improvements.get_proposal(proposal_id)["state"] == "applied"
        replay = await _rollback(main, service, proposal_id, msg_id="rollback-2")
        assert replay["error"] == "conflict", replay
        assert len(t.writes()) == 2
        assert t.installed() == installed

    asyncio.run(within(run()))


# ---- 4. code: approval -> worker PR -> exact-head review -> operator merge ---


def test_drill_code_change_from_correction_to_merge_and_revert(monkeypatch, tmp_path):
    """The code target end to end. GitHub is read only; the operator merges,
    and a merged change is undone by a revert PR the operator merges too."""
    monkeypatch.setattr(code_flow, "repository_root", lambda: cf.REPO)
    cf.use_github_state(monkeypatch)
    monkeypatch.setattr(code_flow, "fetch_base", lambda repo: cf.MAIN)
    t = Target("code", "agent-status", None, cf.BRIEF, None, None, None)

    async def run():
        main, service, *_ = await setup()
        proposal_id, command = await _correct_and_batch(main, service, t)

        # The live gate: an engine without the spawn features refuses with
        # no state change and nothing queued.
        cf.credential(tmp_path)
        gated = await cf.approve(main, service, command, ready=False)
        assert gated["error"] == "code_flow_unavailable"
        assert cf.proposal(proposal_id)["state"] == "pending"
        assert cf.children() == []

        assert (await cf.approve(main, service, command, msg="ev-2"))["state"] == (
            "approved"
        )
        zeta = cf.FakeZeta()
        assert await code_flow.spawn_pending(zeta, "root") == 1
        cf.complete("run-1")
        github = cf.FakeGitHub(ci={cf.H1: "failure"})
        assert code_flow.reconcile(github) is True  # PR found: review its head
        await code_flow.spawn_pending(zeta, "root")
        cf.complete("run-2", head=cf.H1, verdict="pass")

        # CI failure on the reviewed head: not review-ready.
        code_flow.reconcile(github)
        detail = cf.proposal(proposal_id)
        assert detail["state"] == "approved"
        assert detail["pr"]["review_verdict"] == "pass"
        assert detail["pr"]["ci_state"] == "red"

        # A pushed fix moves the head: the old review no longer counts.
        github.pulls = [cf.pull(7, cf.H2)]
        github.ci[cf.H2] = "success"
        assert code_flow.reconcile(github) is True
        detail = cf.proposal(proposal_id)
        assert detail["state"] == "approved"
        assert detail["pr"]["head_changed_after_review"] is True
        # Facts are per head: the red CI and the pass of the old head are gone,
        # and CI is read on the new head.
        assert detail["pr"]["head_sha"] == cf.H2
        assert detail["pr"]["ci_state"] == "green"
        assert detail["pr"]["review_verdict"] is None

        # The reviewer of the new head fails to run: blocked, no silent retry.
        await code_flow.spawn_pending(zeta, "root")
        cf.complete("run-3", head=cf.H2, verdict=None)
        for _ in range(3):
            code_flow.reconcile(github)
            await code_flow.spawn_pending(zeta, "root")
        assert cf.proposal(proposal_id)["code"]["blocked_reason"] == (
            "review_failed_to_run"
        )
        reviews = [c for c in cf.children() if c["role"] == "reviewer"]
        assert len(reviews) == 2

        # One fresh exact approval: one more review of the same head, which passes.
        await cf.approve(main, service, command, msg="ev-3")
        assert code_flow.reconcile(github) is True
        await code_flow.spawn_pending(zeta, "root")
        cf.complete("run-4", head=cf.H2, verdict="pass")
        code_flow.reconcile(github)
        assert cf.proposal(proposal_id)["state"] == "review_ready"

        # The operator merges on GitHub; the agent records the fact only.
        github.pulls = [cf.pull(7, cf.H2, state="closed", merged=True)]
        code_flow.reconcile(github)
        detail = cf.proposal(proposal_id)
        assert detail["state"] == "applied"
        assert detail["transitions"][-1]["target_revision_after"] == cf.MERGE
        assert {c[0] for c in github.calls} <= {"repo_json", "workflow_runs"}

        # Rollback of code is a revert PR, never `rollback IMP-`: refused with
        # no spawn and no state change.
        spawned = len(zeta.calls)
        refused = await _rollback(main, service, proposal_id, msg_id="rollback-1")
        assert refused["error"] == "unsupported_target_kind", refused
        assert cf.proposal(proposal_id)["state"] == "applied"
        assert await code_flow.spawn_pending(zeta, "root") == 0
        assert len(zeta.calls) == spawned
        _assert_private(CORRECTION)

    asyncio.run(within(run()))
