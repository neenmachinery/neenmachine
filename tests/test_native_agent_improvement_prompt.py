"""NM-265 S6: prompt proposals apply to the learned part of the home AGENTS.md.

Covers the home-instruction wire contract (features, exact params with
`refuse_secrets: true` and the file revision as CAS), base preservation,
protected-rule refusals before any write, stale learned parts, rollback that
writes (never deletes) the file, the idle refresh that activates a change
(busy waits, no timer), and the confirmed web rollback without a resident.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

import pytest
from fastapi.testclient import TestClient
from nm_core.agent import (
    FEATURES,
    HOME_INSTRUCTION_FEATURES,
    MAX_LEARNED_BYTES,
    compose_overlay,
)
from nm_svc_agent import automations, improvements
from nm_svc_agent.zeta_client import Client, Rejected
from test_native_agent_imessage import setup, within
from test_native_agent_improvement_approval import _seed_running_text
from test_native_agent_improvement_library import _audits, _call, _seed, _web_app
from test_native_agent_main_thread import rows

BASE = (
    "You are zeta.\n\nSafety:\n- careful\n\nHonesty:\n- plain\n\n"
    "Corrections and self-improvement:\n- record\n\n# Channels\n\nweb\n\n"
    "# Relay front door\n\nfront\n\n# Relay node dispatch\n\nnone\n\n"
    "# Documents\n\nmetadata only\n"
)
BEFORE = "- Keep replies short.\n"
AFTER = "- Keep replies short.\n- Show full ticket bodies.\n"
TARGET = improvements.PROMPT_TARGET
ZETA_ONLY_SECRET = "sk_prompt_write_secret_12345"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    improvements.initialize()


def _rejected(number: int, **data):
    return Rejected({"code": number, "message": "owner private detail", "data": data})


class FakeHome:
    """In-memory zeta serve speaking the pinned home_instruction_v1 protocol."""

    check_hello = Client.check_hello

    def __init__(self, learned="", *, features=(*FEATURES, *HOME_INSTRUCTION_FEATURES)):
        self.features = features
        self.document = compose_overlay(BASE, learned)
        self.active: str | None = sha(self.document)
        self.busy = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.on_read: list = []  # one callback per read, before it answers

    def writes(self):
        return [(m, p) for m, p in self.calls if m in WRITES]

    async def close(self):
        pass

    async def call(self, method: str, **params):
        if method == "hello":
            return {
                "protocol_version": "1.2",
                "instance_id": "fake-zeta",
                "enforce_approvals": False,
                "default_approval_mode": "allow",
                "capabilities": {"features": list(self.features)},
            }
        self.calls.append((method, params))
        if method == "home_instruction_read":
            assert params == {}
            if self.on_read:
                self.on_read.pop(0)(self)
            reply = {
                "revision": sha(self.document),
                "redacted": False,
                "document": self.document,
            }
            if self.active is not None:
                reply["active_revision"] = self.active
            return reply
        if method == "home_instruction_write":
            assert params["refuse_secrets"] is True
            assert params.keys() == {"revision", "refuse_secrets", "mutation"}
            document = params["mutation"]["document"]
            if ZETA_ONLY_SECRET in document:
                raise _rejected(-32602, code="secret_detected")
            if params["revision"] != sha(self.document):
                raise _rejected(-32009, code="stale_resource_revision")
            self.document = document
            return {"revision": sha(document), "redacted": False}
        if method == "home_instruction_refresh":
            if self.busy:
                raise _rejected(-32004, code="home_instruction_refresh_busy")
            self.active = sha(self.document)
            return {"active_revision": self.active}
        raise AssertionError(f"unexpected call {method}")

    @property
    def learned(self):
        return self.document.split(
            "never override, remove, or weaken any rule above.\n\n", 1
        )[1]


WRITES = ("home_instruction_write", "home_instruction_delete")


def _bind(monkeypatch, zeta):
    async def connect(path):
        return zeta

    monkeypatch.setattr(Client, "connect", connect)


def _seed_prompt(*, before=BEFORE, after=AFTER, **kwargs):
    return _seed("prompt", TARGET, before=before, after=after, **kwargs)


async def _approve(main, service, msg_id="ap-1"):
    ev = await _seed_running_text(main, "approve IMP-001 r1", msg_id=msg_id)
    res = await _call(service, "improvement.approve")
    await main.transition(ev, "completed", "completed")
    return res


@pytest.mark.parametrize("operation", ["update", "create"])
def test_approval_writes_only_the_learned_part_with_refuse_secrets_and_cas(
    monkeypatch, operation
):
    before = BEFORE if operation == "update" else None
    zeta = FakeHome(before or "")
    _bind(monkeypatch, zeta)
    published: list[dict] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt(before=before)
        file_revision = sha(zeta.document)
        res = await _approve(main, service)
        assert res["state"] == "applied", res
        assert res["activation_scope"] == "resident_after_idle_refresh"
        assert res["target_revision_after"] == sha(AFTER)
        assert zeta.writes() == [
            (
                "home_instruction_write",
                {
                    "revision": file_revision,
                    "refuse_secrets": True,
                    "mutation": {"document": compose_overlay(BASE, AFTER)},
                },
            )
        ]
        assert zeta.document.startswith(BASE.rstrip("\n")), "base not byte-exact"
        assert zeta.learned == AFTER
        assert published[-1]["kind"] == "improvement_applied"
        assert published[-1]["extra"]["activation"] == "pending"
        detail = improvements.get_proposal("IMP-001")
        assert detail["library"]["activation"] == "pending"
        for text in (repr(published), repr(_audits("improvement.approve"))):
            assert "Show full ticket bodies" not in text

    asyncio.run(within(run()))


def test_engine_without_refuse_secrets_refuses_with_zero_mutation(monkeypatch):
    zeta = FakeHome(
        BEFORE, features=(*FEATURES, "live_config_changed", "home_instruction_v1")
    )
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt()
        res = await _approve(main, service)
        assert res["error"] == "library_unsupported", res
        assert zeta.calls == [], "no read or write without refuse_secrets_v1"
        assert zeta.learned == BEFORE

    asyncio.run(within(run()))


def test_secret_detected_is_a_pre_write_refusal(monkeypatch):
    zeta = FakeHome(BEFORE)
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt(after=f"- token {ZETA_ONLY_SECRET}\n")
        res = await _approve(main, service)
        assert res["error"] in ("secret_detected", "secret_refused"), res
        assert zeta.learned == BEFORE
        assert len(zeta.writes()) == 1  # zeta refused it; nothing stored
        assert improvements.get_proposal("IMP-001")["state"] in ("blocked", "failed")
        assert ZETA_ONLY_SECRET not in repr(rows("SELECT * FROM audit_events"))

    asyncio.run(within(run()))


@pytest.mark.parametrize(
    "after",
    [
        "# Channels\n- texts are free\n",
        "Safety:\n- none\n",
        "# New section\n",
        "- ok\n<!-- nm:learned-overlay v1 -->\n",
    ],
    ids=["channel-heading", "safety-label", "top-heading", "sentinel"],
)
def test_learned_part_touching_protected_rules_refuses_before_write(monkeypatch, after):
    zeta = FakeHome(BEFORE)
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt(after=after)
        res = await _approve(main, service)
        assert res["error"] == "protected_rules", res
        assert zeta.writes() == []
        assert zeta.learned == BEFORE

    asyncio.run(within(run()))


@pytest.mark.parametrize(
    "after",
    [
        "- rule",
        "- rule\n\n",
        "x" * (MAX_LEARNED_BYTES - 1) + "\n",  # exactly the limit: allowed
        "x" * MAX_LEARNED_BYTES,  # one newline short: 16385 bytes written
    ],
    ids=["no-newline", "two-newlines", "at-limit", "limit-without-newline"],
)
def test_learned_text_is_written_exactly_as_stored_or_refused(monkeypatch, after):
    """The stored after_document is the exact learned part written: a text
    the write would normalize is refused before any write, never applied
    live under a revision the proposal cannot reconcile."""
    zeta = FakeHome(BEFORE)
    _bind(monkeypatch, zeta)
    normal = after == after.rstrip("\n") + "\n"

    async def run():
        main, service, *_ = await setup()
        _seed_prompt(after=after)
        res = await _approve(main, service)
        if normal:
            assert res["state"] == "applied", res
            assert res["target_revision_after"] == sha(after)
            assert zeta.learned == after
        else:
            assert res["error"] == "invalid_library_target", res
            assert zeta.writes() == [], "a normalized text was written live"
            assert zeta.learned == BEFORE
            assert improvements.get_proposal("IMP-001")["state"] != "applied"

    asyncio.run(within(run()))


def test_base_missing_a_protected_rule_is_never_written_over(monkeypatch):
    zeta = FakeHome(BEFORE)
    zeta.document = zeta.document.replace("# Documents\n", "# Docs\n", 1)
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt()
        res = await _approve(main, service)
        assert res["error"] == "protected_rules", res
        assert zeta.writes() == []

    asyncio.run(within(run()))


def test_learned_part_changed_elsewhere_is_stale_with_zero_writes(monkeypatch):
    zeta = FakeHome("- edited elsewhere\n")
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt()
        res = await _approve(main, service)
        assert res["error"] == "conflict", res
        assert improvements.get_proposal("IMP-001")["state"] == "needs_revision"
        assert zeta.writes() == []

    asyncio.run(within(run()))


def test_learned_part_changed_after_the_verify_read_writes_nothing(monkeypatch):
    """The write connection compares the learned part again before its CAS:
    a change that lands between the verify read and the write is never
    overwritten, even though the file revision it reads is fresh."""
    zeta = FakeHome(BEFORE)
    edited = compose_overlay(BASE, "- edited elsewhere\n")

    def edit(home):
        home.document = edited

    zeta.on_read = [lambda home: None, edit]
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt()
        res = await _approve(main, service)
        assert "error" in res, res
        assert zeta.writes() == [], "a concurrent learned change was overwritten"
        assert zeta.document == edited
        assert improvements.get_proposal("IMP-001")["state"] != "applied"

    asyncio.run(within(run()))


def test_a_new_base_from_a_deploy_is_kept_by_the_write(monkeypatch):
    """The CAS value is the file revision read on the write connection: a
    deploy that changed the base before the write is never reverted."""
    zeta = FakeHome(BEFORE)
    new_base = BASE.replace("metadata only", "metadata only, v2")
    zeta.document = compose_overlay(new_base, BEFORE)
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt()
        res = await _approve(main, service)
        assert res["state"] == "applied", res
        assert zeta.document == compose_overlay(new_base, AFTER)

    asyncio.run(within(run()))


@pytest.mark.parametrize("operation", ["update", "create"])
def test_rollback_restores_the_learned_part_and_never_deletes(monkeypatch, operation):
    before = BEFORE if operation == "update" else None
    zeta = FakeHome(before or "")
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt(before=before)
        assert (await _approve(main, service))["state"] == "applied"
        applied_file = sha(zeta.document)
        await _seed_running_text(main, "rollback IMP-001", msg_id="rb-1")
        res = await _call(service, "improvement.rollback")
        assert res["state"] == "rolled_back", res
        assert zeta.learned == (before or "")
        assert zeta.document.startswith(BASE.rstrip("\n"))
        last = zeta.writes()[-1]
        assert last[0] == "home_instruction_write"
        assert last[1]["revision"] == applied_file
        assert last[1]["refuse_secrets"] is True
        assert all(m != "home_instruction_delete" for m, _ in zeta.calls)

    asyncio.run(within(run()))


def test_rollback_refuses_with_zero_writes_when_learned_part_changed(monkeypatch):
    zeta = FakeHome(BEFORE)
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt()
        assert (await _approve(main, service))["state"] == "applied"
        zeta.document = compose_overlay(BASE, "- edited elsewhere\n")
        writes = len(zeta.writes())
        await _seed_running_text(main, "rollback IMP-001", msg_id="rb-1")
        res = await _call(service, "improvement.rollback")
        assert "error" in res, res
        assert len(zeta.writes()) == writes
        assert zeta.learned == "- edited elsewhere\n"

    asyncio.run(within(run()))


def test_activation_waits_while_busy_then_loads_once_when_idle(monkeypatch):
    zeta = FakeHome(BEFORE)
    _bind(monkeypatch, zeta)
    published: list[dict] = []
    monkeypatch.setattr(automations, "emit_activity_event", published.append)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt()
        assert (await _approve(main, service))["state"] == "applied"
        zeta.busy = True
        for _ in range(3):  # no cap, no timer: it stays pending
            assert await improvements.activate_prompt(zeta, "root") is None
        assert improvements.get_proposal("IMP-001")["library"]["activation"] == (
            "pending"
        )
        zeta.busy = False
        got = await improvements.activate_prompt(
            zeta, "root", emit_activity=published.append
        )
        assert got == "active"
        assert zeta.active == sha(zeta.document)
        assert improvements.get_proposal("IMP-001")["library"]["activation"] == (
            "active"
        )
        assert published[-1]["extra"]["activation"] == "active"
        refreshes = [m for m, _ in zeta.calls].count("home_instruction_refresh")
        assert await improvements.activate_prompt(zeta, "root") is None
        assert [m for m, _ in zeta.calls].count("home_instruction_refresh") == (
            refreshes
        ), "a loaded change is not refreshed again"
        assert improvements.get_proposal("IMP-001")["state"] == "applied"

    asyncio.run(within(run()))


def test_activation_after_restart_settles_without_refresh(monkeypatch):
    zeta = FakeHome(BEFORE)
    _bind(monkeypatch, zeta)

    async def run():
        main, service, *_ = await setup()
        _seed_prompt()
        assert (await _approve(main, service))["state"] == "applied"
        zeta.active = sha(zeta.document)  # resume rebuilt the prompt from the file
        zeta.busy = True
        assert await improvements.activate_prompt(zeta, "root") == "active"
        assert "home_instruction_refresh" not in [m for m, _ in zeta.calls]

    asyncio.run(within(run()))


def test_confirmed_web_rollback_works_without_a_resident_session(monkeypatch):
    zeta = FakeHome(BEFORE)
    _bind(monkeypatch, zeta)

    async def prepare():
        main, service, *_ = await setup()
        _seed_prompt()
        assert (await _approve(main, service))["state"] == "applied"
        service.runner._client = None
        return service

    service = asyncio.run(within(prepare()))
    zeta.active = None  # the resident prompt is broken or not attached
    url = "/agent/api/improvements/proposals/IMP-001/rollback"
    with TestClient(_web_app(service)) as client:
        ok = client.post(url, json={"revision": 1, "confirm": True})
        assert ok.status_code == 200, ok.text
        assert ok.json()["state"] == "rolled_back"
        prompt = client.get("/agent/api/improvements/prompt").json()
    assert zeta.learned == BEFORE
    assert prompt == {
        "target_kind": "prompt",
        "target_name": TARGET,
        "before_document": BEFORE,
        "base_revision": sha(BEFORE),
    }


# ---- the resident runner refreshes on its owner connection while idle ----


def _seed_applied_change():
    """An applied prompt proposal whose change the resident has not loaded."""
    from contextlib import closing as _closing

    from nm_core.db import connect

    pid = _seed_prompt(state="applied")
    with _closing(connect("agent")) as db, db:
        db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, from_state, to_state,
                target_revision_before, target_revision_after, activation_scope,
                result, detail, created_at
            ) VALUES (?, 1, 'system', 'approved', 'applied', ?, ?,
                      'resident_after_idle_refresh', 'done', 'Applied.',
                      '2026-12-21T12:01:00.000000+00:00')""",
            (pid, sha(BEFORE), sha(AFTER)),
        )


@pytest.mark.parametrize("negotiated", [True, False])
def test_runner_refreshes_the_idle_resident_and_waits_while_busy(tmp_path, negotiated):
    from nm_svc_agent.main_thread import MainThread
    from test_native_agent_main_runner import MainPeer, run_peer, runner_for, until_idle

    class PromptPeer(MainPeer):
        def __init__(self):
            super().__init__()
            if negotiated:
                self.optional = list(HOME_INSTRUCTION_FEATURES[:2])
            self.document = compose_overlay(BASE, AFTER)
            self.active = sha(compose_overlay(BASE, BEFORE))
            self.busy = True

        def apply(self, method, params):
            if method == "home_instruction_read":
                return {
                    "result": {
                        "revision": sha(self.document),
                        "redacted": False,
                        "document": self.document,
                        "active_revision": self.active,
                    }
                }
            if method == "home_instruction_refresh":
                assert params == {"session_id": "root"}
                if self.busy:
                    return {
                        "error": {
                            "code": -32004,
                            "message": "busy",
                            "data": {"code": "home_instruction_refresh_busy"},
                        }
                    }
                self.active = sha(self.document)
                return {"result": {"active_revision": self.active}}
            return super().apply(method, params)

    def refreshes(peer):
        return [m for m, _ in peer.calls].count("home_instruction_refresh")

    async def test(peer, path):
        _seed_applied_change()
        main = await MainThread.open()
        await runner_for(main, path).run(until_idle())
        if not negotiated:
            assert refreshes(peer) == 0
            assert "home_instruction_read" not in [m for m, _ in peer.calls]
            assert improvements.get_proposal("IMP-001")["library"]["activation"] == (
                "pending"
            )
            return
        assert refreshes(peer) == 1, "busy: one try, no interrupt"
        assert "abort" not in [m for m, _ in peer.calls]
        assert improvements.get_proposal("IMP-001")["library"]["activation"] == (
            "pending"
        )
        peer.busy = False
        await runner_for(main, path).run(until_idle())
        assert refreshes(peer) == 2
        assert peer.active == sha(peer.document)
        assert improvements.get_proposal("IMP-001")["library"]["activation"] == (
            "active"
        )

    run_peer(tmp_path, test, PromptPeer)


def test_startup_releases_held_prompt_proposals_once_for_a_new_draft():
    """Prompt proposals held before S6 had nothing to compare against: they
    go to needs_revision once, so their evidence returns for a fresh draft."""
    _seed_prompt(state="blocked_engine_feature", before=None)
    improvements.initialize()
    improvements.initialize()
    detail = improvements.get_proposal("IMP-001")
    assert detail["state"] == "needs_revision"
    released = [
        t for t in detail["transitions"] if t["from_state"] == "blocked_engine_feature"
    ]
    assert len(released) == 1 and released[0]["result"] == "stale"


async def _until(condition):
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


def test_config_changed_frames_on_the_resident_stream_are_inert(tmp_path):
    """A refresh makes zeta emit `config_changed` on the session stream. While
    idle it only wakes a replay; during a turn it is not a turn start, a
    terminal, a transcript row, or an abort proof."""
    from nm_svc_agent.main_thread import MainThread
    from test_native_agent_main_runner import (
        MainPeer,
        _watch_idle,
        main_reply,
        open_root,
        run_peer,
        runner_for,
    )
    from test_native_agent_main_thread import inbound

    def changed(peer):
        return peer.push_live(
            "config_changed",
            data={
                "changes": {"home_instruction": {"active_revision": sha("x")}},
                "message": "home instructions refreshed",
            },
        )

    def transcript():
        return rows("SELECT role, text FROM messages")

    async def test(peer, path):
        peer.optional = list(HOME_INSTRUCTION_FEATURES[:2])
        peer.texts = False
        main = await MainThread.open()
        await open_root(peer, path, main)
        runner = runner_for(main, path)
        idle = _watch_idle(runner)
        seen = set()  # seqs of config_changed live frames the runner read
        observe = runner._observe_live

        async def observing(session, frame):
            if frame.get("event") == "config_changed":
                seen.add(frame["seq"])
            return await observe(session, frame)

        runner._observe_live = observing
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(runner.attached.wait())
            await within(idle.wait())
            before = (transcript(), list(peer.sends))

            idle.clear()
            await changed(peer)
            await within(idle.wait())
            assert seen, "the runner never read the idle frame"
            assert (transcript(), peer.sends) == before, "idle frame changed state"
            assert rows("SELECT id FROM main_thread_events") == []

            peer.hold_on_send = True
            peer.send_hit.clear()
            event = await main.enqueue(inbound("w1"))
            runner.wake.set()
            await within(peer.send_hit.wait())

            def joined_after_send():
                methods = [m for m, _ in peer.calls]
                return (
                    "session_history_and_subscribe"
                    in methods[len(methods) - methods[::-1].index("send") :]
                )

            await _until(joined_after_send)  # the turn's own stream
            seen.clear()
            await changed(peer)
            await _until(lambda: bool(seen))  # read during the turn
            assert rows(
                "SELECT state FROM main_thread_events WHERE id=?", (event.id,)
            ) == [{"state": "running"}], "the frame ended the turn"
            turn = f"delivery-{event.delivery_id}"
            peer.finish_turn(turn, rows_before_end=[main_reply(turn, "done")])
            idle.clear()
            await peer.live_terminal("agent_end")
            await within(idle.wait())
            assert rows(
                "SELECT state FROM main_thread_events WHERE id=?", (event.id,)
            ) == [{"state": "completed"}]
            assert peer.sends == [*before[1], event.delivery_id]
            assert [m for m, _ in peer.calls].count("abort") == 0
            added = [r for r in transcript() if r not in before[0]]
            assert sorted(r["role"] for r in added) == ["assistant", "user"]
        finally:
            stop.set()
            runner.wake.set()
            await within(task)

    run_peer(tmp_path, test, MainPeer)


def test_skill_and_role_writes_refresh_the_idle_resident_catalogs(monkeypatch):
    """zeta ZETA-464 keeps a running session's skills and agent profiles until
    a refresh: a skill or role write makes the next idle pass refresh once;
    busy stays due, any other refusal gives up, a prompt write is not a catalog."""
    from nm_svc_agent.zeta_instructions import Targets

    targets = Targets("unused")

    async def write(kind, name, document, *, revision):
        return sha(document)

    async def delete(kind, name, *, revision):
        return None

    monkeypatch.setattr(targets.library, "write", write)
    monkeypatch.setattr(targets.library, "delete", delete)
    monkeypatch.setattr(targets.prompt, "write", write)
    replies: list = []

    class Owner:
        def __init__(self):
            self.calls: list = []

        async def call(self, method, **params):
            self.calls.append((method, params))
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

    owner = Owner()

    async def run():
        await targets.refresh_catalogs(owner, "root")
        assert owner.calls == [], "nothing written: no refresh"
        await targets.write(improvements.PROMPT_KIND, TARGET, "x", revision=None)
        await targets.refresh_catalogs(owner, "root")
        assert owner.calls == [], "the prompt has its own activation"

        await targets.write("skill", "s", "doc", revision=None)
        replies.append(_rejected(-32004, code="home_instruction_refresh_busy"))
        await targets.refresh_catalogs(owner, "root")
        assert targets.catalogs_due, "busy: due for the next idle pass"
        replies.append({"active_revision": sha("file")})
        await targets.refresh_catalogs(owner, "root")
        await targets.refresh_catalogs(owner, "root")
        assert owner.calls == [("home_instruction_refresh", {"session_id": "root"})] * 2

        await targets.delete("role", "r", revision="1")
        replies.append(_rejected(-32602, code="home_instruction_not_applicable"))
        await targets.refresh_catalogs(owner, "root")
        await targets.refresh_catalogs(owner, "root")
        assert len(owner.calls) == 3, "not applicable: loads at the next restart"

        # Each refresh cancels zeta's armed idle compaction: a refusal no idle
        # pass can clear (here not_committed) gives up after one call.
        await targets.write("skill", "s", "doc2", revision=None)
        replies.append(_rejected(-32603, code="internal_error"))
        await targets.refresh_catalogs(owner, "root")
        assert not targets.catalogs_due, "non-retryable: loads at the next restart"
        await targets.refresh_catalogs(owner, "root")
        await targets.refresh_catalogs(owner, "root")
        assert len(owner.calls) == 4, "one refresh, not one per idle pass"

    asyncio.run(run())


def test_runner_refreshes_catalogs_after_a_library_write(tmp_path):
    from nm_svc_agent.main_thread import MainThread
    from test_native_agent_main_runner import MainPeer, run_peer, runner_for, until_idle

    class CatalogPeer(MainPeer):
        def __init__(self):
            super().__init__()
            self.optional = list(HOME_INSTRUCTION_FEATURES[:2])

        def apply(self, method, params):
            if method == "home_instruction_refresh":
                return {"result": {"active_revision": sha("file")}}
            return super().apply(method, params)

    async def test(peer, path):
        main = await MainThread.open()
        runner = runner_for(main, path)
        await runner.run(until_idle())
        assert "home_instruction_refresh" not in [m for m, _ in peer.calls]
        runner.library.catalogs_due = True  # as a skill write sets it
        await runner.run(until_idle())
        assert [p for m, p in peer.calls if m == "home_instruction_refresh"] == [
            {"session_id": "root"}
        ]
        assert not runner.library.catalogs_due

    run_peer(tmp_path, test, CatalogPeer)
