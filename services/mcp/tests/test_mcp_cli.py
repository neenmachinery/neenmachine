import ast
import json
import os
import pty
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

CLI = Path(__file__).resolve().parents[3] / "web/public/mcp/cli"
KEY = "KEY-CANARY-" + "k" * 32
CODE = "good-code"
SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "per_page": {"type": "integer"},
        "ratio": {"type": "number"},
        "draft": {"type": "boolean"},
        "labels": {"type": ["array", "null"]},
        "filter": {"type": "object"},
        "camelName": {"type": "string"},
    },
}
TOOLS = [
    {
        "server": "github",
        "name": "search",
        "class": "read",
        "description": "Search things.\nMore text.",
        "input_schema": SCHEMA,
    },
    {
        "server": "linear",
        "name": "make",
        "class": "write",
        "description": "Make one.",
        "input_schema": {"type": "object"},
    },
]


class StandIn:
    """The gateway's plain HTTP surface: enroll, tools, call."""

    def __init__(self):
        self.calls = []
        self.keys = {KEY}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def _handler(stand):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def authed(self):
                header = self.headers.get("Authorization", "")
                return header.startswith("Bearer ") and header[7:] in stand.keys

            def do_GET(self):
                url = urlsplit(self.path)
                if url.path != "/mcp/api/tools":
                    return self.reply(404, {})
                if not self.authed():
                    return self.reply(401, {"code": "unauthorized"})
                only = parse_qs(url.query).get("server", [None])[0]
                tools = [t for t in TOOLS if only in (None, t["server"])]
                self.reply(200, {"tools": tools})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/mcp/api/enroll":
                    if body != {"code": CODE, "name": "laptop"}:
                        return self.reply(401, {"code": "unauthorized"})
                    return self.reply(201, {"client_id": "c" * 32, "key": KEY})
                if not self.authed():
                    return self.reply(401, {"code": "unauthorized"})
                stand.calls.append(body)
                if body["tool"] == "denied":
                    refusal = {"error": "not_granted", "server": body["server"]}
                    return self.reply(403, {**refusal, "hint": "No grant."})
                if body["tool"] == "down":
                    refusal = {"error": "server_unavailable", "hint": "Retry."}
                    return self.reply(502, refusal)
                text = [{"type": "text", "text": "\x1b[31mresult"}]
                failed = body["tool"] == "fails"
                self.reply(
                    200,
                    {"content": text, "structured_content": None, "is_error": failed},
                )

        return Handler


@pytest.fixture
def gateway():
    stand = StandIn()
    try:
        yield stand
    finally:
        stand.server.shutdown()
        stand.server.server_close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in ("NM_MCP_KEY", "NM_MCP_SERVER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def nm(*args, stdin="", env=None):
    run = subprocess.run(
        [sys.executable, str(CLI), *args],
        input=stdin,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, **(env or {})},
    )
    assert KEY not in run.stderr
    return run


def private(path):
    return stat.S_IMODE(path.stat().st_mode) == 0o600


def enrolled(home, gateway):
    assert nm("configure", gateway.origin).returncode == 0
    run = nm("enroll", "--name", "laptop", stdin=CODE + "\n")
    assert run.returncode == 0, run.stderr
    assert KEY not in run.stdout
    return home / ".config/nm-mcp"


def test_runs_on_python_3_9():
    ast.parse(CLI.read_text(), feature_version=(3, 9))
    assert stat.S_IMODE(CLI.stat().st_mode) & 0o111


def test_configure_and_enroll_keep_the_key_private(home, gateway):
    for origin in ("http://example.test", "https://h.test/path", "ftp://h.test"):
        assert nm("configure", origin).returncode == 2
    assert nm("enroll", "--name", "laptop", stdin=CODE).returncode == 2
    assert nm("configure", gateway.origin).returncode == 0
    assert nm("enroll", "--name", "laptop", stdin="wrong\n").returncode == 3
    assert not (home / ".config/nm-mcp/key").exists()

    folder = enrolled(home, gateway)
    assert private(folder / "config.json") and private(folder / "key")
    assert (folder / "key").read_text().strip() == KEY

    (folder / "key").chmod(0o644)
    run = nm("tools")
    assert run.returncode == 2 and "0600" in run.stderr


def test_tools_describe_and_exit_codes(home, gateway):
    enrolled(home, gateway)
    run = nm("tools")
    assert run.returncode == 0
    assert run.stdout.splitlines() == [
        "github\tsearch\tread\tSearch things.",
        "linear\tmake\twrite\tMake one.",
    ]
    assert nm("tools", "linear").stdout.startswith("linear\tmake")
    described = json.loads(nm("describe", "github", "search").stdout)
    assert described["input_schema"] == SCHEMA
    assert nm("describe", "github", "nope").returncode == 2

    ok = nm("call", "linear", "make")
    assert (ok.returncode, ok.stdout) == (0, "?[31mresult\n")
    assert nm("call", "linear", "fails").returncode == 1
    assert nm("call", "linear", "down").returncode == 1
    denied = nm("call", "linear", "denied")
    assert denied.returncode == 3 and "not_granted" in denied.stderr

    gateway.keys.clear()
    assert nm("tools").returncode == 3
    assert nm("call", "linear", "make").returncode == 3


def test_flags_map_to_schema_types_and_unknown_flags_fail_first(home, gateway):
    enrolled(home, gateway)
    run = nm(
        "call",
        "github",
        "search",
        "--json",
        '{"query": "base", "extra": 1}',
        "--query",
        "is:open",
        "--per-page",
        "5",
        "--ratio=0.5",
        "--draft",
        "--labels",
        '["a", "b"]',
        "--filter",
        '{"x": true}',
        "--camelName",
        "c",
    )
    assert run.returncode == 0, run.stderr
    assert gateway.calls[-1] == {
        "server": "github",
        "tool": "search",
        "arguments": {
            "query": "is:open",
            "extra": 1,
            "per_page": 5,
            "ratio": 0.5,
            "draft": True,
            "labels": ["a", "b"],
            "filter": {"x": True},
            "camelName": "c",
        },
    }
    assert nm("call", "github", "search", "--no-draft").returncode == 0
    assert gateway.calls[-1]["arguments"] == {"draft": False}
    assert nm("call", "github", "search", "--draft", "false").returncode == 0
    assert gateway.calls[-1]["arguments"] == {"draft": False}

    made = len(gateway.calls)
    for bad in (
        ["--nope", "1"],
        ["--per-page", "five"],
        ["--ratio", "nan"],
        ["--labels", '{"a": 1}'],
        ["--query"],
        ["--json", "[1]"],
        ["stray"],
    ):
        run = nm("call", "github", "search", *bad)
        assert run.returncode == 2, (bad, run.stderr)
    assert len(gateway.calls) == made


def test_env_file_key_stdout_and_env_override(home, gateway, tmp_path):
    folder = enrolled(home, gateway)
    target = tmp_path / "node" / "hub.env"
    run = nm("env-file", str(target))
    assert run.returncode == 0 and KEY not in run.stdout
    assert private(target) and target.read_text() == f"HUB_KEY={KEY}\n"

    piped = nm("key", "--stdout")
    assert (piped.returncode, piped.stdout) == (0, KEY + "\n")
    assert nm("key").returncode == 2

    leader, follower = pty.openpty()
    try:
        tty = subprocess.run(
            [sys.executable, str(CLI), "key", "--stdout"],
            stdout=follower,
            check=False,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        os.close(follower)
        follower = None
        seen = b""
        try:
            while chunk := os.read(leader, 4096):
                seen += chunk
        except OSError:
            pass
    finally:
        if follower is not None:
            os.close(follower)
        os.close(leader)
    assert tty.returncode == 2 and KEY.encode() not in seen
    assert "terminal" in tty.stderr

    (folder / "key").unlink()
    assert nm("tools").returncode == 2
    other = "OTHER-" + "o" * 30
    gateway.keys.add(other)
    assert nm("tools", env={"NM_MCP_KEY": other}).returncode == 0
