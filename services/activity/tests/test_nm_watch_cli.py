"""nm-watch (web/public/activity/cli) against a stand-in activity server."""

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

CLI = Path(__file__).resolve().parents[3] / "web/public/activity/cli"


def event(id, **extra):
    return {"id": id, "source": "github", "kind": "pr_merged", "extra": extra}


class StandIn:
    """Answers each request with `respond(query)`: a (status, body) pair, or
    None to drop the connection without a reply."""

    def __init__(self, respond):
        self.requests = []
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                stand_in.requests.append((url.path, query))
                reply = respond(query)
                if reply is None:
                    self.close_connection = True
                    return
                status, body = reply
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def run(tmp_path):
    servers = []

    def run(respond, *args):
        server = StandIn(respond)
        servers.append(server)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "NM_WATCH_SERVER": server.origin,
        }
        done = subprocess.run(
            [sys.executable, str(CLI), *args],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return done, server.requests

    yield run
    for server in servers:
        server.close()


def page(events, cursor, **flags):
    return 200, {
        "events": events,
        "cursor": cursor,
        "timed_out": False,
        "reset_required": False,
        **flags,
    }


def test_wait_prints_matches_as_json_lines_and_exits_0(run):
    done, requests = run(
        lambda query: page([event(7, number=541), event(9, number=541)], "9"),
        "wait",
        "--kind",
        "pr_merged,pr_closed",
        "--match",
        "number=541",
        "--count",
        "2",
    )
    assert done.returncode == 0, done.stderr
    assert [json.loads(line) for line in done.stdout.splitlines()] == [
        event(7, number=541),
        event(9, number=541),
    ]
    assert done.stderr == ""
    path, query = requests[0]
    assert path == "/activity/api/events/wait"
    assert query["after"] == ["0"]
    assert query["kind"] == ["pr_merged,pr_closed"]
    assert query["match"] == ["number=541"]
    assert float(query["timeout"][0]) <= 55


def test_timeout_exits_124_after_the_wall_clock_deadline(run):
    def respond(query):
        time.sleep(min(float(query["timeout"][0]), 5))
        return page([], "12", timed_out=True)

    started = time.time()
    done, requests = run(respond, "wait", "--new", "--timeout", "1.5")
    assert done.returncode == 124
    assert done.stdout == ""
    assert 1.4 <= time.time() - started < 15
    assert requests[0][1]["after"] == ["latest"]
    assert all(float(q["timeout"][0]) <= 1.5 for _, q in requests)
    assert all(q["after"] == ["12"] for _, q in requests[1:])


def test_rejected_filter_exits_3_with_the_server_message(run):
    done, _ = run(
        lambda query: (400, {"detail": "unknown activity kind"}),
        "wait",
        "--kind",
        "nope",
    )
    assert done.returncode == 3
    assert done.stdout == ""
    assert "unknown activity kind" in done.stderr


def test_reset_required_with_after_exits_4(run):
    done, _ = run(
        lambda query: page([], "5", reset_required=True), "wait", "--after", "900"
    )
    assert done.returncode == 4
    assert done.stdout == ""
    assert "--after 0" in done.stderr


def test_state_resumes_after_the_last_printed_event(run, tmp_path):
    def respond(query):
        after = int(query["after"][0])
        return page([event(after + 1)], str(after + 1))

    first, _ = run(respond, "wait", "--state", "pr", "--after", "40")
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["id"] == 41
    state = tmp_path / "state/nm-watch/pr.json"
    assert json.loads(state.read_text()) == {"cursor": "41"}
    assert state.stat().st_mode & 0o777 == 0o600

    second, requests = run(respond, "wait", "--state", "pr")
    assert second.returncode == 0, second.stderr
    assert requests[0][1]["after"] == ["41"]
    assert json.loads(second.stdout)["id"] == 42
    assert json.loads(state.read_text()) == {"cursor": "42"}


def test_dropped_connection_is_retried_with_the_same_cursor(run):
    calls = []

    def respond(query):
        calls.append(query["after"][0])
        if len(calls) == 1:
            return None
        return page([event(3)], "3")

    done, _ = run(respond, "-v", "wait", "--after", "2")
    assert done.returncode == 0
    assert json.loads(done.stdout)["id"] == 3
    assert calls == ["2", "2"]
    assert "retry in" in done.stderr
