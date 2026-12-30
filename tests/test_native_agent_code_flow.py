"""NM-265 S7: approved code proposal -> host-spawned worker PR -> fresh review of
the exact head, with merge outside the agent.

Fakes stand in for zeta serve (`child_run_spawn`) and GitHub (GET only). Covers
the live gate, the deterministic spawn request and its idempotent retry,
structured completion capture, PR correlation, exact-head review invalidation,
CI on the exact head, merged/closed facts, the no-merge surface, the privacy of
rendered contracts, and the provisioned profiles.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import tomllib
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from nm_core import agent_github
from nm_core.agent import (
    CHILD_RUN_SPAWN_REPOSITORY,
    CODE_AGENT_PROFILES,
    CODE_FLOW_FEATURES,
)
from nm_core.db import connect
from nm_core.github import WorkflowRun
from nm_platform import agent_zeta
from nm_svc_agent import code_flow, improvement_tools, improvements, provision
from nm_svc_agent.zeta_client import RESIDENT_OPTIONAL, Rejected
from test_native_agent_imessage import setup, within
from test_native_agent_improvement_approval import (
    _call_approve,
    _seed_memory_proposal,
    _seed_running_text,
)
from test_native_agent_main_thread import rows

H1 = "a" * 40
H2 = "b" * 40
BASE = "c" * 40
MAIN = "e" * 40  # origin/main after the pre-spawn fetch
MERGE = "d" * 40
REPO = "/checkouts/machine"
BRIEF = "Show the queue length in the status line."
CANARIES = ("CANARY-SUMMARY-7731", "CANARY-EXPECTED-7732", "CANARY-RATIONALE-7733")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    improvements.initialize()
    monkeypatch.setattr(code_flow, "repository_root", lambda: REPO)
    monkeypatch.setattr(
        code_flow, "fetch_base", lambda repo: FETCHES.append(repo) or MAIN
    )
    FETCHES.clear()


FETCHES: list[str] = []


def credential(tmp_path, mode=0o600):
    path = agent_github.token_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_text("never read")
    os.chmod(path, mode)
    return path


def seed(public_id="IMP-001", **fields):
    return _seed_memory_proposal(
        public_id=public_id,
        target_kind="code",
        target_name="agent-status",
        title="Status line shows queue length",
        rationale=f"Operator said so. {CANARIES[2]}",
        after_document=BRIEF,
        base_revision=None,
        **fields,
    )


def link_canary_correction(pid):
    """A linked correction whose text must never leave agent.db."""
    with closing(connect("agent")) as db, db:
        cid = db.execute(
            """INSERT INTO improvement_corrections (
                   public_id, source, event_id, channel, event_at, actor, area,
                   severity, class_key, summary, expected, confirmed, state, created_at
               ) VALUES ('COR-9', 'operator_correction', 'ev-c', 'web',
                         '2026-12-21T12:00:00+00:00', 'operator', 'code', 'low',
                         'status.queue', ?, ?, 1, 'linked', '2026-12-21T12:00:00+00:00')""",
            CANARIES[:2],
        ).lastrowid
        db.execute(
            "INSERT INTO improvement_proposal_evidence VALUES (?, 1, ?)", (pid, cid)
        )


async def approve(main, service, text="approve IMP-001 r1", *, ready=True, msg="ev-1"):
    service.runner.code_flow_ready = ready
    if (active := await main.active()) is not None:
        await main.transition(active.id, "completed", "completed")
    await _seed_running_text(main, text, msg_id=msg)
    return await _call_approve(service)


def children():
    return rows("SELECT * FROM improvement_code_children ORDER BY created_at, rowid")


def proposal(public_id="IMP-001"):
    return improvements.get_proposal(public_id)


class FakeZeta:
    """child_run_spawn replies by a queue of outcomes; session_history serves
    `history` as one newest page."""

    def __init__(self, *outcomes, history=()):
        self.calls = []
        self.reads = []
        self.outcomes = list(outcomes)
        self.history = list(history)
        self.runs = 0

    async def call(self, method, **params):
        if method == "session_history":
            self.reads.append(params)
            return {"messages": self.history, "next_before": None}
        assert method == "child_run_spawn", method
        self.calls.append(params)
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        self.runs += 1
        return {
            "data": {
                "accepted": True,
                "run_id": f"run-{self.runs}",
                "duplicate": outcome == "duplicate",
                "worktree": {
                    "path": f"{REPO}/.worktrees/x",
                    "branch": "b",
                    "base": "origin/main",
                    "base_sha": BASE,
                },
            }
        }


def rejected(number, code):
    return Rejected({"code": number, "message": "private", "data": {"code": code}})


def pull(number=7, head=H1, *, state="open", merged=False, branch="imp-001-r1"):
    return {
        "number": number,
        "html_url": f"https://github.com/neenmachinery/neenmachine/pull/{number}",
        "state": state,
        "merged_at": "2026-12-26T10:00:00Z" if merged else None,
        "merge_commit_sha": MERGE if merged else None,
        "head": {
            "sha": head,
            "ref": branch,
            "repo": {"full_name": "neenmachinery/neenmachine"},
        },
        "base": {"ref": "main"},
    }


class FakeGitHub:
    """GET-only stand-in for nm_core.github.GitHub."""

    def __init__(self, pulls=None, ci=None):
        self.pulls = [pull()] if pulls is None else pulls
        self.ci = ci or {}
        self.calls = []

    def repo_json(self, repo, *segments, **query):
        self.calls.append(("repo_json", repo, segments, query))
        assert repo == "neenmachinery/neenmachine"
        if segments == ("pulls",):
            assert query["head"] == "neenmachinery:imp-001-r1"
            assert query["base"] == "main" and query["state"] == "all"
            return self.pulls
        assert segments[0] == "pulls" and len(segments) == 2
        return next(p for p in self.pulls if str(p["number"]) == segments[1])

    def workflow_runs(self, repo, *, head_sha=None, event=None, **_):
        self.calls.append(("workflow_runs", repo, head_sha, event))
        assert event == "pull_request"
        conclusion = self.ci.get(head_sha)
        if conclusion is None:
            return []
        status = "in_progress" if conclusion == "running" else "completed"
        return [
            WorkflowRun(
                1, "ci", head_sha, status, None if status != "completed" else conclusion
            )
        ]


def completion_rows(
    run_id, *, status="completed", report="done", head=H1, verdict=None
):
    return [
        {"id": "x", "role": "user"},
        {
            "id": f"n-{run_id}",
            "role": "system",
            "notification": {
                "kind": "agent_completion",
                "child_instance_id": run_id,
                "status": status,
                "report_status": report,
                "summary": "PRIVATE SUMMARY TEXT",
                "head_sha": head,
                "verdict": verdict,
            },
        },
    ]


def complete(run_id, **fields):
    return code_flow.capture(code_flow.completions(completion_rows(run_id, **fields)))


async def approved_and_spawned(tmp_path, main, service):
    credential(tmp_path)
    seed()
    assert (await approve(main, service))["state"] == "approved"
    zeta = FakeZeta()
    assert await code_flow.spawn_pending(zeta, "root") == 1
    return zeta


def run(check):
    asyncio.run(within(check()))


# ---- live gate ---------------------------------------------------------------


def test_resident_asks_for_all_three_spawn_features_and_names_repository_once():
    assert set(CODE_FLOW_FEATURES) <= set(RESIDENT_OPTIONAL)
    assert CHILD_RUN_SPAWN_REPOSITORY == "child_run_spawn_worktree_repository_v1"
    source = "".join(
        Path(p).read_text()
        for p in (
            code_flow.__file__,
            improvements.__file__,
            provision.__file__,
            agent_zeta.__file__,
        )
    )
    assert "child_run_spawn_worktree_repository_v1" not in source


@pytest.mark.parametrize("case", ["no_features", "no_credential", "shared_credential"])
def test_live_gate_refuses_with_no_state_change_and_zero_spawn(tmp_path, case):
    async def check():
        main, service, *_ = await setup()
        if case != "no_credential":
            credential(tmp_path, 0o644 if case == "shared_credential" else 0o600)
        seed()
        reply = await approve(main, service, ready=case != "no_features")
        assert reply["error"] == "code_flow_unavailable"
        assert reply["detail"] == code_flow.UNAVAILABLE_TEXT
        # The detail page reads the same gate.
        assert code_flow.gate_open(case != "no_features") is False
        detail = proposal()
        assert detail["state"] == "pending"
        assert len(detail["transitions"]) == 1
        assert detail["code"] is None
        assert children() == []
        zeta = FakeZeta()
        assert await code_flow.spawn_pending(zeta, "root") == 0
        assert zeta.calls == []

    run(check)


def test_gate_open_approval_queues_one_worker_and_repeat_event_replays(tmp_path):
    async def check():
        main, service, *_ = await setup()
        credential(tmp_path)
        seed()
        first = await approve(main, service)
        assert first["state"] == "approved" and first["already_approved"] is False
        assert first["operation"] == "code_pr"
        again = await _call_approve(service)
        assert again["already_approved"] is True
        assert again["transition_id"] == first["transition_id"]
        [worker] = children()
        assert worker["role"] == "worker" and worker["state"] == "spawn_pending"
        assert worker["operation_id"] == "nm265:IMP-001:r1:worker:1"
        assert worker["branch"] == "imp-001-r1" and worker["repository"] == REPO
        assert proposal()["state"] == "approved"
        assert agent_github.token_path(tmp_path).read_text() == "never read"

    run(check)


def test_non_operator_and_near_miss_events_never_queue_a_worker(tmp_path):
    async def check():
        main, service, *_ = await setup()
        credential(tmp_path)
        seed()
        assert (await approve(main, service, "approve IMP-001 r1 please"))["error"] == (
            "approval_text_mismatch"
        )
        rows_before = children()
        with closing(connect("agent")) as db, db:
            db.execute(
                "UPDATE main_thread_events SET channel='host', text='approve IMP-001 r1'"
            )
        assert (await _call_approve(service))["error"] == "not_operator_event"
        assert children() == rows_before == []
        assert proposal()["state"] == "pending"

    run(check)


def test_approve_schema_stays_empty_and_there_is_no_merge_surface():
    action = improvement_tools.ACTIONS[improvement_tools.APPROVE]
    assert action.SCHEMA["properties"] == {}
    assert action.SCHEMA.get("additionalProperties") is False
    assert not any("merge" in name for name in improvement_tools.ACTIONS)
    with pytest.raises(improvements.ImprovementError):
        improvements.parse_approval_command("merge IMP-001 r1")
    text = Path(code_flow.__file__).read_text()
    # No merge call: GitHub is read with GET only, and zeta only spawns.
    assert "gh pr merge" not in text.replace("`gh pr merge`, ", "")
    for forbidden in ("/merge", "auto_merge", "enablePullRequestAutoMerge", '"PUT"'):
        assert forbidden not in text
    tree = ast.parse(text)
    literals = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert not literals & {"merge", "merges", "PUT", "POST", "PATCH", "squash"}
    # GitHub is touched only through the two GET readers.
    github_calls = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "github"
    }
    assert github_calls == {"repo_json", "workflow_runs"}


# ---- spawn: deterministic request, idempotent retry ------------------------


def test_spawn_sends_exact_request_once_and_records_the_run(tmp_path):
    async def check():
        main, service, *_ = await setup()
        zeta = await approved_and_spawned(tmp_path, main, service)
        [call] = zeta.calls
        assert call["session_id"] == "root"
        assert call["agent_type"] == "nm-code-worker"
        assert call["background"] is True
        assert call["operation_id"] == "nm265:IMP-001:r1:worker:1"
        # The base is the origin/main SHA fetched just before the spawn.
        assert call["worktree"] == {
            "name": "imp-001-r1-worker-1",
            "base": MAIN,
            "branch": "imp-001-r1",
            "repository": REPO,
        }
        assert "cwd" not in call
        assert FETCHES == [REPO]
        [worker] = children()
        assert worker["state"] == "spawned" and worker["run_id"] == "run-1"
        assert worker["base"] == MAIN and worker["base_sha"] == BASE
        # Nothing left to send, and nothing pending means no fetch.
        assert await code_flow.spawn_pending(zeta, "root") == 0
        assert len(zeta.calls) == 1 and FETCHES == [REPO]

    run(check)


def test_busy_spawn_retries_byte_identical_request_and_adopts_duplicate(tmp_path):
    async def check():
        main, service, *_ = await setup()
        credential(tmp_path)
        seed()
        await approve(main, service)
        zeta = FakeZeta(rejected(-32004, "operation_busy"), "duplicate")
        assert await code_flow.spawn_pending(zeta, "root") == 0
        assert children()[0]["state"] == "spawn_unknown"
        # A restart re-renders the same bytes from the immutable revision.
        assert await code_flow.spawn_pending(zeta, "root") == 1
        first, second = zeta.calls
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
        assert children()[0]["state"] == "spawned"

    run(check)


def test_refused_spawn_blocks_and_a_fresh_approval_retries_with_a_new_operation(
    tmp_path,
):
    async def check():
        main, service, *_ = await setup()
        credential(tmp_path)
        seed()
        await approve(main, service)
        zeta = FakeZeta(rejected(-32602, "invalid_params"))
        await code_flow.spawn_pending(zeta, "root")
        detail = proposal()
        assert detail["state"] == "blocked"
        assert detail["code"]["blocked_reason"] == "invalid_params"
        reply = await approve(main, service, msg="ev-2")
        assert reply["state"] == "approved"
        ops = [c["operation_id"] for c in children()]
        assert ops == ["nm265:IMP-001:r1:worker:1", "nm265:IMP-001:r1:worker:2"]
        # Attempt 1 may have left its branch: the retry gets its own.
        assert [c["branch"] for c in children()] == ["imp-001-r1", "imp-001-r1-2"]
        await code_flow.spawn_pending(zeta, "root")
        assert zeta.calls[-1]["operation_id"] == "nm265:IMP-001:r1:worker:2"
        assert zeta.calls[-1]["worktree"]["branch"] == "imp-001-r1-2"
        assert "imp-001-r1-2" in zeta.calls[-1]["task"]

    run(check)


def test_failed_fetch_leaves_the_spawn_pending_and_sends_nothing(tmp_path, monkeypatch):
    async def check():
        main, service, *_ = await setup()
        credential(tmp_path)
        seed()
        await approve(main, service)
        monkeypatch.setattr(code_flow, "fetch_base", lambda repo: None)
        zeta = FakeZeta()
        assert await code_flow.spawn_pending(zeta, "root") == 0
        assert zeta.calls == []
        [worker] = children()
        assert worker["state"] == "spawn_pending" and worker["base"] == "origin/main"
        assert proposal()["state"] == "approved"

    run(check)


def test_duplicate_spawn_of_an_ended_run_captures_its_completion(tmp_path):
    async def check():
        main, service, *_ = await setup()
        credential(tmp_path)
        seed()
        await approve(main, service)
        # The first send was lost; the run ended and its completion row passed
        # the replay cursor before the retry bound the run id.
        assert complete("run-1") == 0
        zeta = FakeZeta("duplicate", history=completion_rows("run-1"))
        assert await code_flow.spawn_pending(zeta, "root") == 1
        [worker] = children()
        assert worker["state"] == "ended" and worker["report_head_sha"] == H1
        assert zeta.reads == [{"session_id": "root"}]
        assert code_flow.reconcile(FakeGitHub()) is True  # reviewer queued

    run(check)


def test_contract_drift_is_refused_and_never_sent(tmp_path, monkeypatch):
    async def check():
        main, service, *_ = await setup()
        credential(tmp_path)
        seed()
        await approve(main, service)
        original = code_flow.render_worker_task
        monkeypatch.setattr(
            code_flow,
            "render_worker_task",
            lambda *a: original(*a) + "extra",
        )
        zeta = FakeZeta()
        assert await code_flow.spawn_pending(zeta, "root") == 0
        assert zeta.calls == []
        assert children()[0]["error_code"] == "contract_drift"
        assert proposal()["state"] == "blocked"

    run(check)


# ---- privacy of rendered contracts -------------------------------------------


def test_rendered_contracts_carry_the_brief_and_no_correction_text(tmp_path):
    async def check():
        main, service, *_ = await setup()
        credential(tmp_path)
        pid = seed()
        link_canary_correction(pid)
        await approve(main, service)
        zeta = FakeZeta()
        await code_flow.spawn_pending(zeta, "root")
        complete("run-1")
        assert code_flow.reconcile(FakeGitHub())
        await code_flow.spawn_pending(zeta, "root")
        _worker_call, reviewer_call = zeta.calls
        assert reviewer_call["agent_type"] == "nm-code-reviewer"
        assert reviewer_call["worktree"] == {
            "name": "imp-001-r1-review-aaaaaaaaaaaa-1",
            "base": H1,
            "repository": REPO,
        }
        for call in zeta.calls:
            task = call["task"]
            assert BRIEF in task
            assert "not allowed: " in task and "merge" in task.split("not allowed:")[1]
            public = json.dumps(
                {k: v for k, v in call.items() if k != "task"}, sort_keys=True
            )
            for secret in (*CANARIES, "Operator said so", str(tmp_path)):
                assert secret not in task
                assert secret not in public
        assert f"head_sha={H1}" in reviewer_call["task"]
        assert BASE in reviewer_call["task"] and "#7" in reviewer_call["task"]

    run(check)


def test_secret_or_data_dir_in_a_render_is_refused(tmp_path):
    with pytest.raises(improvements.ImprovementError) as exc:
        code_flow._check_task(f"see {tmp_path}/agent/zeta")
    assert exc.value.code == "private_path"
    with pytest.raises(improvements.ImprovementError) as exc:
        code_flow._check_task("token ghp_" + "A1b2C3d4E5" * 4)
    assert exc.value.code == "secret_detected"


# ---- completion capture --------------------------------------------------------


def test_capture_takes_structured_fields_of_bound_runs_only(tmp_path):
    async def check():
        main, service, *_ = await setup()
        await approved_and_spawned(tmp_path, main, service)
        assert complete("run-unbound") == 0
        assert complete("run-1", head="not-a-sha") == 1
        assert complete("run-1") == 0  # once
        [worker] = children()
        assert worker["state"] == "ended" and worker["report_head_sha"] is None
        assert "PRIVATE SUMMARY TEXT" not in json.dumps(
            rows("SELECT * FROM improvement_code_children")
        )

    run(check)


# ---- GitHub reconcile ----------------------------------------------------------


@pytest.mark.parametrize(
    "pulls,code",
    [
        ([], "pr_missing"),
        ([pull(7), pull(8)], "pr_mismatch"),
        ([pull(7, H2)], "pr_mismatch"),
        ([pull(7, branch="other")], "pr_mismatch"),
    ],
)
def test_pr_must_match_the_worker_report(tmp_path, pulls, code):
    async def check():
        main, service, *_ = await setup()
        await approved_and_spawned(tmp_path, main, service)
        complete("run-1")
        assert code_flow.reconcile(FakeGitHub(pulls)) is False
        detail = proposal()
        assert detail["state"] == "blocked"
        assert detail["code"]["blocked_reason"] == code
        assert [c["role"] for c in children()] == ["worker"]

    run(check)


@pytest.mark.parametrize("status,report", [("error", None), ("completed", "failed")])
def test_worker_without_a_done_report_fails(tmp_path, status, report):
    async def check():
        main, service, *_ = await setup()
        await approved_and_spawned(tmp_path, main, service)
        complete("run-1", status=status, report=report)
        code_flow.reconcile(FakeGitHub())
        assert proposal()["state"] == "failed"

    run(check)


async def reviewed(tmp_path, main, service, *, verdict="pass", head=H1, ci="success"):
    zeta = await approved_and_spawned(tmp_path, main, service)
    complete("run-1")
    github = FakeGitHub(ci={H1: ci, H2: ci})
    assert code_flow.reconcile(github) is True
    await code_flow.spawn_pending(zeta, "root")
    complete("run-2", head=head, verdict=verdict)
    code_flow.reconcile(github)
    return zeta, github


def test_pass_on_the_exact_head_with_green_ci_is_review_ready(tmp_path):
    async def check():
        main, service, *_ = await setup()
        _, github = await reviewed(tmp_path, main, service)
        detail = proposal()
        assert detail["state"] == "review_ready"
        assert detail["pr"] == {
            "number": 7,
            "url": "https://github.com/neenmachinery/neenmachine/pull/7",
            "head_sha": H1,
            "review_verdict": "pass",
            "ci_state": "green",
            "head_changed_after_review": False,
        }
        assert detail["code"]["reviewer"]["verdict"] == "pass"
        assert detail["code"]["merge_policy"] == code_flow.MERGE_POLICY_NOTE
        # A second round with nothing new appends nothing.
        count = len(proposal()["transitions"])
        code_flow.reconcile(github)
        assert len(proposal()["transitions"]) == count
        assert {c[0] for c in github.calls} <= {"repo_json", "workflow_runs"}

    run(check)


@pytest.mark.parametrize(
    "verdict,head", [("pass", H2), ("inconclusive", H1), (None, H1)]
)
def test_verdict_counts_only_for_the_exact_head(tmp_path, verdict, head):
    async def check():
        main, service, *_ = await setup()
        await reviewed(tmp_path, main, service, verdict=verdict, head=head)
        detail = proposal()
        assert detail["state"] == "blocked"
        assert detail["code"]["blocked_reason"] == "review_failed_to_run"
        assert detail["pr"]["review_verdict"] is None
        # A fresh exact approval: the next GitHub round reviews the same head.
        await approve(main, service, msg="ev-2")
        assert code_flow.reconcile(FakeGitHub(ci={H1: "success"})) is True
        reviewers = [c for c in children() if c["role"] == "reviewer"]
        assert [r["operation_id"] for r in reviewers] == [
            f"nm265:IMP-001:r1:review:{H1}:1",
            f"nm265:IMP-001:r1:review:{H1}:2",
        ]

    run(check)


def test_review_retry_after_the_head_moved_reviews_only_the_new_head(tmp_path):
    async def check():
        main, service, *_ = await setup()
        zeta, _ = await reviewed(tmp_path, main, service, verdict=None)
        assert proposal()["code"]["blocked_reason"] == "review_failed_to_run"
        await approve(main, service, msg="ev-2")
        github = FakeGitHub([pull(7, H2)], ci={H2: "success"})
        assert code_flow.reconcile(github) is True
        reviewers = [c for c in children() if c["role"] == "reviewer"]
        assert [r["operation_id"] for r in reviewers] == [
            f"nm265:IMP-001:r1:review:{H1}:1",
            f"nm265:IMP-001:r1:review:{H2}:1",
        ]
        await code_flow.spawn_pending(zeta, "root")
        assert zeta.calls[-1]["worktree"]["base"] == H2

    run(check)


def test_worker_run_completion_never_counts_as_a_review(tmp_path):
    async def check():
        main, service, *_ = await setup()
        zeta = await approved_and_spawned(tmp_path, main, service)
        complete("run-1", verdict="pass")
        github = FakeGitHub(ci={H1: "success"})
        code_flow.reconcile(github)
        assert proposal()["state"] == "approved"
        assert proposal()["pr"]["review_verdict"] is None
        await code_flow.spawn_pending(zeta, "root")
        code_flow.reconcile(github)
        assert proposal()["state"] == "approved"

    run(check)


def _ops(role):
    return [c["operation_id"] for c in children() if c["role"] == role]


async def _failed_review_retry(main, service, tmp_path):
    """(a)-(c) for a reviewer run that ends without a verdict."""
    zeta, _ = await reviewed(tmp_path, main, service, verdict=None)
    github = FakeGitHub(ci={H1: "success"})
    run_id = 2
    for approval in (2, 3):
        assert proposal()["code"]["blocked_reason"] == "review_failed_to_run"
        before = len(_ops("reviewer"))
        await approve(main, service, msg=f"ev-{approval}")
        # (a)/(c) one fresh approval authorizes exactly one retry reviewer.
        assert code_flow.reconcile(github) is True
        assert len(_ops("reviewer")) == before + 1
        await code_flow.spawn_pending(zeta, "root")
        run_id += 1
        complete(f"run-{run_id}", verdict=None)
        # (b) the retry fails too: blocked, and no further reviewer however
        # many GitHub rounds pass.
        for _ in range(4):
            code_flow.reconcile(github)
            await code_flow.spawn_pending(zeta, "root")
        assert len(_ops("reviewer")) == before + 1
        assert proposal()["state"] == "blocked"
    assert _ops("reviewer") == [f"nm265:IMP-001:r1:review:{H1}:{n}" for n in (1, 2, 3)]


async def _refused_worker_retry(main, service, tmp_path):
    """(d) the same rule for a worker whose spawn is refused."""
    credential(tmp_path)
    seed()
    await approve(main, service)
    zeta = FakeZeta(*[rejected(-32602, "invalid_params")] * 3)
    await code_flow.spawn_pending(zeta, "root")
    for approval in (2, 3):
        assert proposal()["state"] == "blocked"
        before = len(_ops("worker"))
        await approve(main, service, msg=f"ev-{approval}")
        assert len(_ops("worker")) == before + 1
        for _ in range(4):
            await code_flow.spawn_pending(zeta, "root")
            code_flow.reconcile(FakeGitHub())
        assert len(_ops("worker")) == before + 1
        assert proposal()["state"] == "blocked"
    assert _ops("worker") == [f"nm265:IMP-001:r1:worker:{n}" for n in (1, 2, 3)]


@pytest.mark.parametrize(
    "scenario", [_failed_review_retry, _refused_worker_retry], ids=["review", "worker"]
)
def test_each_fresh_approval_authorizes_exactly_one_retry(tmp_path, scenario):
    async def check():
        main, service, *_ = await setup()
        await scenario(main, service, tmp_path)

    run(check)


def test_fail_verdict_needs_revision(tmp_path):
    async def check():
        main, service, *_ = await setup()
        await reviewed(tmp_path, main, service, verdict="fail")
        assert proposal()["state"] == "needs_revision"
        assert proposal()["pr"]["review_verdict"] == "fail"

    run(check)


def test_pass_with_pending_or_red_ci_is_not_review_ready(tmp_path):
    async def check():
        main, service, *_ = await setup()
        _, github = await reviewed(tmp_path, main, service, ci="running")
        assert proposal()["state"] == "approved"
        assert proposal()["pr"]["ci_state"] == "pending"
        github.ci[H1] = "success"
        code_flow.reconcile(github)
        assert proposal()["state"] == "review_ready"
        github.ci[H1] = "failure"
        code_flow.reconcile(github)
        assert proposal()["state"] == "approved"
        assert proposal()["pr"]["ci_state"] == "red"

    run(check)


def test_ci_while_reviewer_runs_records_only_on_change(tmp_path):
    async def check():
        main, service, *_ = await setup()
        zeta = await approved_and_spawned(tmp_path, main, service)
        complete("run-1")
        github = FakeGitHub(ci={H1: "running"})
        assert code_flow.reconcile(github) is True
        await code_flow.spawn_pending(zeta, "root")
        before = len(proposal()["transitions"])
        assert code_flow.reconcile(github) is False
        assert code_flow.reconcile(github) is False
        assert len(proposal()["transitions"]) == before
        assert proposal()["pr"]["ci_state"] == "pending"
        github.ci[H1] = "failure"
        assert code_flow.reconcile(github) is False
        transitions = proposal()["transitions"]
        assert len(transitions) == before + 1
        assert transitions[-1]["detail"] == "code flow: ci red"
        assert proposal()["pr"]["ci_state"] == "red"
        assert code_flow.reconcile(github) is False
        assert len(proposal()["transitions"]) == before + 1

    run(check)


def test_head_change_after_review_invalidates_it_and_reviews_the_new_head(tmp_path):
    async def check():
        main, service, *_ = await setup()
        zeta, github = await reviewed(tmp_path, main, service)
        assert proposal()["state"] == "review_ready"
        github.pulls = [pull(7, H2)]
        github.ci[H2] = "running"
        assert code_flow.reconcile(github) is True
        detail = proposal()
        assert detail["state"] == "approved"
        assert detail["pr"]["head_sha"] == H2
        assert detail["pr"]["head_changed_after_review"] is True
        assert detail["pr"]["review_verdict"] is None  # the pass was for H1
        assert detail["pr"]["ci_state"] == "pending"  # read on H2, not H1's green
        await code_flow.spawn_pending(zeta, "root")
        assert zeta.calls[-1]["operation_id"] == f"nm265:IMP-001:r1:review:{H2}:1"
        # While the new reviewer runs, CI on the new head is still recorded.
        github.ci[H2] = "success"
        code_flow.reconcile(github)
        detail = proposal()
        assert detail["state"] == "approved"
        assert detail["pr"]["ci_state"] == "green", detail["pr"]
        assert detail["pr"]["review_verdict"] is None
        complete("run-3", head=H2, verdict="pass")
        code_flow.reconcile(github)
        assert proposal()["state"] == "review_ready"
        assert proposal()["pr"]["head_sha"] == H2

    run(check)


@pytest.mark.parametrize("merged", [True, False])
def test_merged_or_closed_on_github_is_recorded_not_done_by_the_agent(tmp_path, merged):
    async def check():
        main, service, *_ = await setup()
        _, github = await reviewed(tmp_path, main, service)
        github.pulls = [pull(7, state="closed", merged=merged)]
        code_flow.reconcile(github)
        detail = proposal()
        assert detail["state"] == ("applied" if merged else "failed")
        assert detail["code"]["github"] == (
            {"outcome": "merged", "merge_sha": MERGE}
            if merged
            else {"outcome": "closed", "merge_sha": None}
        )
        last = detail["transitions"][-1]
        assert last["target_revision_after"] == (MERGE if merged else None)
        assert last["actor"] == "system"

    run(check)


# ---- poller --------------------------------------------------------------------


def test_poller_reads_github_at_most_once_per_interval_and_wakes_for_spawns(tmp_path):
    async def check():
        main, service, *_ = await setup()
        await approved_and_spawned(tmp_path, main, service)
        complete("run-1")
        github = FakeGitHub()
        made, wakes = [], []
        now = [1000.0]
        stop, kick = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(
            code_flow.poll(
                stop,
                kick=kick,
                wake=lambda: wakes.append(1),
                ready=lambda: True,
                github=lambda: made.append(1) or github,
                interval=60,
                clock=lambda: now[0],
            )
        )
        for _ in range(50):
            await asyncio.sleep(0.01)
            if wakes:
                break
        assert len(made) == 1 and wakes  # reviewer queued -> runner woken
        for _ in range(3):
            kick.set()
            await asyncio.sleep(0.05)
        assert len(made) == 1  # kicks inside 60 s read nothing
        now[0] += 61
        kick.set()
        for _ in range(50):
            await asyncio.sleep(0.01)
            if len(made) == 2:
                break
        assert len(made) == 2
        stop.set()
        await asyncio.wait_for(task, 5)

    run(check)


def test_poller_survives_an_unexpected_error(tmp_path, monkeypatch):
    async def check():
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("private text")

        monkeypatch.setattr(code_flow, "_has_open_runs", boom)
        stop, kick = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(
            code_flow.poll(stop, kick=kick, wake=lambda: None, ready=lambda: True)
        )
        for _ in range(3):
            for _ in range(50):
                await asyncio.sleep(0.01)
                if len(calls) and not kick.is_set():
                    break
            kick.set()
        for _ in range(50):
            await asyncio.sleep(0.01)
            if len(calls) >= 2:
                break
        assert len(calls) >= 2 and not task.done()
        stop.set()
        await asyncio.wait_for(task, 5)

    run(check)


# ---- provisioning --------------------------------------------------------------


def _frontmatter(text: str) -> dict:
    """The profile metadata as zeta's discovery reads it (`yaml.safe_load`)."""
    lines = text.splitlines()
    assert lines[0] == "---"
    return yaml.safe_load("\n".join(lines[1 : lines.index("---", 1)]))


def test_provisioned_profiles_can_call_finish(monkeypatch):
    # zeta (pin e74a46bd5) `agent/explicit_finish.py` `eligible()`: a native
    # child gets the `finish` tool only when the home's `[agents]
    # explicit_finish` is true AND its profile sets `explicit_finish` and
    # `accepts_follow_ups`, and it runs in the background. Without `finish`
    # a completion has no report_status, head_sha, or verdict.
    monkeypatch.setenv("NM_AGENT_PROVIDER", "claude")
    result = provision.settings(8107, storage_encryption=_Encryption())
    home = tomllib.loads(result["settings.toml"])
    assert home.get("agents", {}).get("explicit_finish") is True
    for path, name in zip(
        CODE_AGENT_PROFILES, ("nm-code-worker", "nm-code-reviewer"), strict=True
    ):
        meta = _frontmatter(result[path])
        assert meta["name"] == name
        assert meta.get("explicit_finish") is True
        assert meta.get("accepts_follow_ups") is True
        assert meta.get("allow_delegation") is False
        # No harness or model: a native child of the configured provider.
        assert not {"harness", "model", "fallback_model"} & meta.keys()
    # `finish` is a runtime tool zeta adds to the reviewer's narrowed list.
    reviewer = _frontmatter(result[CODE_AGENT_PROFILES[1]])
    assert reviewer["tools"] == ["read", "bash", "fetch", "skill", "todo"]
    assert set(CODE_AGENT_PROFILES) <= set(agent_zeta.CONFIG_FILES)
    assert code_flow.WORKER_AGENT == "nm-code-worker"
    assert code_flow.REVIEWER_AGENT == "nm-code-reviewer"


class _Encryption:
    verified = False
