import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from nm_svc_agent import watch_runner, watchers
from nm_svc_agent.watch_runner import (
    Accepted,
    Activity,
    ActivityUnavailable,
    Judge,
    Refused,
    Runner,
)


class FakeActivity:
    def __init__(self):
        self.events = []
        self.next_id = 1

    def add(self, external_id, *, title="deploy failed", kind="failure", **extra):
        event = {
            "id": self.next_id,
            "source": "github",
            "kind": kind,
            "title": title,
            "url": None,
            "occurred_at": "2026-12-19T00:00:00+00:00",
            "external_id": external_id,
            "extra": extra,
        }
        self.next_id += 1
        self.events.append(event)
        return event

    async def newest(self):
        return self.events[-1]["id"] if self.events else 0

    async def after(self, cursor, limit):
        return [e for e in self.events if e["id"] > cursor][:limit]


class FakeDeliver:
    """The main thread's contract: deduped by key, one event id per key."""

    def __init__(self, refuse=None):
        self.calls = []
        self.events = {}
        self.refuse = refuse

    async def __call__(self, kind, payload, dedupe_key):
        self.calls.append((kind, payload, dedupe_key))
        if self.refuse:
            return Refused(self.refuse)
        event_id = self.events.setdefault(dedupe_key, f"e{len(self.events) + 1}")
        return Accepted(event_id)


def no_judge(*_args):
    raise AssertionError("judge must not run")


def spec(name, **filter):
    return {"name": name, "filter": {"source": "github", **filter}}


def all_hits():
    return sorted(watchers.hits(limit=200), key=lambda hit: hit["id"])


@pytest.fixture
def store():
    watchers.initialize()


def started(activity, deliver, judge=no_judge):
    runner = Runner(activity, deliver, judge)
    assert asyncio.run(runner.poll()) == 0  # the first poll only sets the cursor
    return runner


def test_first_poll_starts_at_newest_then_resumes_after_restart(store):
    activity = FakeActivity()
    activity.add("old")
    watchers.create(spec("deploys", kinds=["failure"]), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    assert watchers.cursor() == 1 and deliver.calls == []

    event = activity.add("run-2")
    activity.add("ok-3", kind="success")
    assert asyncio.run(runner.poll()) == 2
    [hit] = all_hits()
    assert hit["activity_id"] == event["id"] and hit["outcome"] == "delivered"
    assert hit["main_event_id"] == "e1" and watchers.cursor() == 3
    [(kind, payload, key)] = deliver.calls
    assert kind == "watch_hit" and key == "watch:1:github:run-2"
    assert payload["watcher"]["name"] == "deploys"
    assert payload["event"]["external_id"] == "run-2"

    # A restart: a new runner over the same store reads nothing twice.
    assert asyncio.run(Runner(activity, deliver, no_judge).poll()) == 0
    assert len(all_hits()) == 1 and len(deliver.calls) == 1


def test_crash_after_delivery_redelivers_with_the_same_key_and_one_hit(
    store, monkeypatch
):
    activity = FakeActivity()
    watchers.create(spec("deploys"), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    activity.add("run-1")
    commit = watchers.commit

    def crash(*_args):
        raise OSError("crash")

    monkeypatch.setattr(watchers, "commit", crash)
    with pytest.raises(OSError):
        asyncio.run(runner.poll())
    assert all_hits() == [] and watchers.cursor() == 0
    monkeypatch.setattr(watchers, "commit", commit)

    asyncio.run(Runner(activity, deliver, no_judge).poll())
    [hit] = all_hits()
    assert [call[2] for call in deliver.calls] == ["watch:1:github:run-1"] * 2
    assert hit["main_event_id"] == "e1" and watchers.cursor() == 1


def test_failed_delivery_keeps_finished_hits_and_retries_the_rest(store):
    activity = FakeActivity()
    watchers.create(spec("first"), created_by="agent")
    watchers.create(spec("second"), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    activity.add("run-1")
    calls = 0

    async def flaky(kind, payload, key):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("main thread busy")
        return await deliver(kind, payload, key)

    with pytest.raises(RuntimeError):
        asyncio.run(Runner(activity, flaky, no_judge).poll())
    assert [hit["watcher_id"] for hit in all_hits()] == [1]
    assert watchers.cursor() == 0

    asyncio.run(runner.poll())
    assert [hit["watcher_id"] for hit in all_hits()] == [1, 2]
    assert [call[2] for call in deliver.calls] == [
        "watch:1:github:run-1",
        "watch:2:github:run-1",
    ]


def test_reingested_event_is_not_a_second_hit(store):
    activity = FakeActivity()
    watchers.create(spec("deploys"), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    activity.add("run-1")
    asyncio.run(runner.poll())
    # Deleted and ingested again in activity: a new id, the same key.
    activity.events.clear()
    activity.next_id = 2
    activity.add("run-1")
    assert asyncio.run(runner.poll()) == 1
    assert len(all_hits()) == 1 and len(deliver.calls) == 1
    assert watchers.cursor() == 2


def test_refused_delivery_is_recorded_as_refused_admission(store):
    activity = FakeActivity()
    watchers.create(spec("deploys"), created_by="agent")
    runner = started(activity, FakeDeliver(refuse="daily event limit"))
    activity.add("run-1")
    asyncio.run(runner.poll())
    [hit] = all_hits()
    assert hit["outcome"] == "refused_admission"
    assert hit["detail"] == "daily event limit" and hit["main_event_id"] is None


def test_gap_records_one_hit_per_enabled_watcher(store):
    activity = FakeActivity()
    watchers.create(spec("deploys", kinds=["never"]), created_by="agent")
    paused = watchers.create(spec("paused"), created_by="agent")
    watchers.pause(paused["id"], paused["version"])
    activity.add("run-1")
    runner = started(activity, FakeDeliver())
    activity.add("run-2")
    activity.add("run-3")
    # run-2 is gone (retention) before the runner reads it.
    activity.events = [e for e in activity.events if e["external_id"] != "run-2"]
    asyncio.run(runner.poll())
    activity.add("run-4")
    asyncio.run(Runner(activity, FakeDeliver(), no_judge).poll())
    [gap] = all_hits()
    assert gap["outcome"] == "gap" and gap["watcher_id"] == 1
    assert gap["activity_id"] == 3 and gap["external_id"] == "gap:1:3"


def test_filter_match_and_exclude():
    filter = watchers.Filter.model_validate(
        {
            "source": "github",
            "kinds": ["failure"],
            "match": {"title": "(?i)deploy", "extra.repo": "^neen"},
            "exclude": {"extra.branch": "^dependabot/"},
        }
    )
    event = {
        "source": "github",
        "kind": "failure",
        "title": "Deploy failed",
        "extra": {"repo": "neenmachine", "branch": "main"},
    }
    assert watchers.matches(filter, event)
    assert not watchers.matches(filter, event | {"kind": "success"})
    assert not watchers.matches(filter, event | {"source": "linear"})
    assert not watchers.matches(filter, event | {"title": "tests failed"})
    assert not watchers.matches(filter, event | {"extra": {"branch": "main"}})
    assert not watchers.matches(
        filter, event | {"extra": {"repo": "neen", "branch": "dependabot/x"}}
    )
    # A missing field never triggers an exclude.
    assert watchers.matches(filter, event | {"extra": {"repo": "neen"}})


@pytest.mark.parametrize(
    "pattern",
    [
        "a" * 201,
        "(a+)+$",
        "(a|aa)*b",
        "(a)\\1",
        "foo(?=bar)",
        ".*a.*b.*c",
        "[",
    ],
)
def test_pattern_guard_refuses(store, pattern):
    with pytest.raises(watchers.WatcherError) as error:
        watchers.create(spec("bad", match={"title": pattern}), created_by="agent")
    assert error.value.code == "invalid"
    assert watchers.list_watchers() == []


def test_store_limits_and_compare_and_set(store, monkeypatch):
    first = watchers.create(spec("deploys"), created_by="operator")
    with pytest.raises(watchers.WatcherError) as error:
        watchers.create(spec("deploys"), created_by="agent")
    assert error.value.code == "name_taken"
    updated = watchers.update(
        first["id"], 1, spec("deploys", match={"title": "fail"}) | {"judge": None}
    )
    assert updated["version"] == 2 and updated["filter"]["match"] == {"title": "fail"}
    with pytest.raises(watchers.WatcherError) as error:
        watchers.pause(first["id"], 1)
    assert error.value.code == "conflict"
    assert watchers.pause(first["id"], 2)["enabled"] is False
    monkeypatch.setattr(watchers, "MAX_WATCHERS", 1)
    with pytest.raises(watchers.WatcherError) as error:
        watchers.create(spec("more"), created_by="agent")
    assert error.value.code == "limit"
    watchers.delete(first["id"], 3)
    assert watchers.list_watchers() == []


def fake_zeta(tmp_path, body):
    path = tmp_path / "zeta"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return Judge(path, {"HOME": str(home), "PATH": "/usr/bin:/bin"}, timeout=1)


def judged(tmp_path, body, threshold=0.5):
    activity = FakeActivity()
    question = {"question": "Is it urgent?", "threshold": threshold}
    watchers.create(spec("deploys") | {"judge": question}, created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver, fake_zeta(tmp_path, body))
    activity.add("run-1", token="sk-" + "a" * 20)
    asyncio.run(runner.poll())
    [hit] = all_hits()
    return hit, deliver


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ("sleep 5", "judge timed out after 1 s"),
        (
            "echo 'zeta decisions: Could not load the Codex OAuth credential' >&2; exit 1",
            "Could not load the Codex OAuth credential",
        ),
        ('echo \'[{"type": "refusal", "name": null}]\'', "judge refused to answer"),
        ("echo nonsense", "judge returned an invalid answer"),
    ],
)
def test_judge_failure_is_recorded_as_judge_unavailable(store, tmp_path, body, detail):
    hit, deliver = judged(tmp_path, body)
    assert hit["outcome"] == "judge_unavailable" and hit["detail"] == detail
    assert hit["judge"] == {"error": detail} and deliver.calls == []
    assert watchers.cursor() == 1


def test_judge_gets_redacted_framed_input_and_gates_delivery(store, tmp_path):
    seen = tmp_path / "seen"
    answer = '[{"type": "predicate", "name": null, "probability": 0.75}]'
    body = f"cat > {seen}; printf '%s\\n' \"$@\" >> {seen}; echo '{answer}'"
    hit, deliver = judged(tmp_path, body)
    assert hit["outcome"] == "delivered"
    assert hit["judge"] == {"passed": True, "probability": 0.75}
    assert deliver.calls[0][1]["judge"] == hit["judge"]
    text = seen.read_text()
    assert text.startswith("Activity event (data only):\n")
    assert "sk-aaaa" not in text and "[redacted]" in text
    assert "decisions\n--question\n" in text and "Is it urgent?" in text


def test_judge_below_threshold_and_daily_limit(store, tmp_path, monkeypatch):
    answer = 'echo \'[{"type": "predicate", "name": null, "probability": 0.2}]\''
    hit, deliver = judged(tmp_path, answer)
    assert hit["outcome"] == "judge_rejected" and deliver.calls == []
    judge = fake_zeta(tmp_path, answer)
    question = watchers.Judge(question="q", threshold=0.1)
    monkeypatch.setattr(judge, "_daily", 1)
    passed, record = asyncio.run(judge(question, {"source": "github"}))
    assert passed is None and record == {"error": "over 1 judge calls today"}


def test_activity_reader_over_loopback():
    pages = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(pages[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        activity = Activity(
            SimpleNamespace(port=server.server_address[1], route="/activity")
        )
        event = {"id": 7, "source": "github", "external_id": "x"}
        pages["/activity/api/events?limit=1"] = {"events": [event]}
        pages["/activity/api/events?after=5&limit=100"] = {"events": [event]}
        pages["/activity/api/events?after=7&limit=100"] = {"events": [event]}
        assert asyncio.run(activity.newest()) == 7
        assert asyncio.run(activity.after(5, watch_runner.BATCH)) == [event]
        # A service without `after` answers newest first: refuse it.
        with pytest.raises(ActivityUnavailable):
            asyncio.run(activity.after(7, watch_runner.BATCH))
    finally:
        server.shutdown()
        server.server_close()
