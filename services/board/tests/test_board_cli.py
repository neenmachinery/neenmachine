import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
from collections import deque
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

CLI = Path(__file__).resolve().parents[3] / "web/public/board/cli"
loader = importlib.machinery.SourceFileLoader("board_cli", str(CLI))
cli = importlib.util.module_from_spec(
    importlib.util.spec_from_loader(loader.name, loader)
)
loader.exec_module(cli)
BID = "b" * 32
PATH = f"/board/api/boards/{BID}"
PID = "prs_mine"
ACTOR = {"kind": "agent", "name": "worker", "login": None}
PRESENCE = {
    "presence_id": PID,
    "status": "working",
    "connected": True,
    "focus": [],
    "target": None,
    "actor": ACTOR,
}
SNAP = {"cursor": 1, "presence": [PRESENCE]}
DELTA = {
    "operation_id": "edit",
    "board_revision": 2,
    "actor": ACTOR,
    "summary": "edit",
    "elements": {"a": None},
    "element_revisions": {"a": 2},
    "occurred_at": "now",
}
REMOVE = {"generation": 3, "kind": "remove", "presence": PRESENCE}


def frame(event, data, identifier=None, newline="\n"):
    return (
        (f"id: {identifier}{newline}" if identifier is not None else "")
        + f"event: {event}{newline}data: "
        + json.dumps(data, ensure_ascii=False)
        + newline * 2
    ).encode()


@pytest.fixture
def fake(tmp_path):
    replies, requests = deque(), []

    class Handler(BaseHTTPRequestHandler):
        def request(self):
            payload = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            requests.append(
                (
                    self.command,
                    self.path,
                    self.headers.get("X-Neenmachine-Author"),
                    json.loads(payload) if payload else None,
                )
            )
            status, media, content, headers = replies.popleft()
            self.send_response(status)
            self.send_header("Content-Type", media)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            if isinstance(content, bytes):
                self.wfile.write(content)
            else:
                for part in content:
                    self.wfile.write(part)
                    self.wfile.flush()

        do_GET = do_POST = do_PATCH = do_DELETE = request

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        origin = f"http://127.0.0.1:{httpd.server_port}"
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("BOARD_SERVER", "BOARD_AUTHOR")
        }
        env.update(HOME=str(tmp_path), no_proxy="*")
        worker = Thread(target=httpd.serve_forever, daemon=True)
        worker.start()

        def reply(body, status=200, media="application/json", **headers):
            replies.append(
                (
                    status,
                    media,
                    json.dumps(body).encode() if isinstance(body, dict) else body,
                    headers,
                )
            )

        def run(*args, pre=(), configured=False):
            return subprocess.run(
                [
                    sys.executable,
                    str(CLI),
                    "--json",
                    *([] if configured else ["--server", origin]),
                    *pre,
                    *args,
                ],
                check=False,
                env=env,
                capture_output=True,
                timeout=6,
            )

        try:
            yield origin, requests, reply, run
        finally:
            httpd.shutdown()
            worker.join(2)


@pytest.mark.parametrize(
    ("args", "method", "suffix", "payload"),
    [
        (
            ("list", "--limit", "1", "--offset", "2"),
            "GET",
            "/board/api/boards?limit=1&offset=2",
            None,
        ),
        (("history", BID, "--before", "3"), "GET", PATH + "/history?before=3", None),
        (
            (
                "work",
                BID,
                "--status",
                "working",
                "--focus",
                "a",
                "--focus",
                "b",
                "--target",
                "2,3",
            ),
            "POST",
            PATH + "/presence",
            {"status": "working", "focus": ["a", "b"], "target": {"x": 2.0, "y": 3.0}},
        ),
        (
            ("work", BID, "--presence", PID, "--status", "working"),
            "PATCH",
            PATH + "/presence/" + PID,
            {"status": "working", "focus": [], "target": None},
        ),
        (
            ("undo", BID, "--presence", PID, "--operation", "op +"),
            "POST",
            PATH + "/operations/op%20%2B/undo",
            {"presence_id": PID},
        ),
        (("done", BID, "--presence", PID), "DELETE", PATH + "/presence/" + PID, None),
    ],
)
def test_commands(fake, args, method, suffix, payload):
    _, requests, reply, run = fake
    reply({"result": True})
    options = () if args[0] in {"list", "history"} else ("--as", "worker")
    output = run(*args, pre=options)
    assert output.returncode == 0, output.stderr
    assert json.loads(output.stdout) == {"result": True}
    assert output.stderr == b""
    assert requests == [(method, suffix, "worker" if options else None, payload)]


def test_configure_read_revision_image_and_apply(fake, tmp_path):
    from test_board import render

    origin, requests, reply, run = fake
    assert run("configure", origin, configured=True).returncode == 0
    config = tmp_path / ".config/board/config.json"
    assert config.stat().st_mode & 0o777 == 0o600
    assert json.loads(config.read_text()) == {"server": origin}
    image = tmp_path / "board.png"
    raw = render.render_png([])[0]
    read = {
        "id": BID,
        "revision": 1,
        "render_url": PATH + "/render.png?revision=1",
        "warnings": [],
    }
    reply(read)
    reply(raw, media="image/png", ETag='"board-revision-1-png-v1"')
    assert run("read", BID, "--image", str(image), configured=True).returncode == 0
    assert image.read_bytes() == raw
    reply({**read, "render_url": PATH + "/render.png?version=1"})
    assert run("read", BID, "--image", str(image), configured=True).returncode != 0
    reply(read)
    reply(raw, media="image/png", ETag='"board-1-png-v1"')
    assert run("read", BID, "--image", str(image), configured=True).returncode != 0
    ops = [
        {
            "op": "move",
            "id": "a",
            "if_revision": 1,
            "after": None,
            "before": {"id": "b", "if_revision": 1},
        }
    ]
    file = tmp_path / "ops.json"
    file.write_text(json.dumps({"operations": ops}))
    reply({"board_revision": 2, "cursor": 2})
    result = run(
        "apply",
        BID,
        "--presence",
        PID,
        "--file",
        str(file),
        "--summary",
        "edit",
        pre=("--as", "worker"),
    )
    assert result.returncode == 0, result.stderr
    assert requests[-1] == (
        "POST",
        PATH + "/apply",
        "worker",
        {"operations": ops, "summary": "edit", "presence_id": PID},
    )


@pytest.mark.parametrize(
    "args",
    [
        ("work", "--status", "ok"),
        ("watch", "--presence", PID, "--after", "0"),
        ("apply", "--presence", PID, "--file", "missing", "--summary", "ok"),
        ("undo", "--presence", PID, "--operation", "edit"),
        ("done", "--presence", PID),
    ],
)
def test_author_required(fake, args):
    _, requests, _, run = fake
    result = run(args[0], BID, *args[1:])
    assert result.returncode == 2
    detail = "agent author is required for this command."
    assert error_json(result, "set --as NAME or BOARD_AUTHOR.") == {
        "ok": False,
        "status": None,
        "code": "missing_author",
        "detail": detail,
    }
    assert not requests


@pytest.mark.parametrize(
    "raw",
    [
        b'{"operations":[],"operations":[{}]}',
        b'{"operations":[{"n":1e900}]}',
        b'{"operations":[{"n":"\\ud800"}]}',
        b'{"operations":[{"n":"\xff"}]}',
        b'{"operations":[{}],"summary":"edit"}',
        b"format board/v1\n",
        b" " * (2 * 1024 * 1024 + 1),
    ],
)
def test_file_validation(fake, tmp_path, raw):
    _, requests, _, run = fake
    file = tmp_path / "ops.json"
    file.write_bytes(raw)
    result = run(
        "apply",
        BID,
        "--presence",
        PID,
        "--file",
        str(file),
        "--summary",
        "edit",
        pre=("--as", "worker"),
    )
    assert result.returncode == 2
    assert error_json(result)["code"] == "invalid_file"
    assert not requests


@pytest.mark.parametrize(
    "args",
    [
        ("claim", BID),
        ("finish", BID),
        ("apply", BID, "--turn", "old"),
        ("apply", BID, "--version", "1"),
    ],
)
def test_removed_commands_are_usage_errors(fake, args):
    _, requests, _, run = fake
    result = run(*args)
    assert result.returncode == 2
    assert error_json(result)["code"] == "usage"
    assert not requests


def error_json(result, fix=None):
    assert result.stdout == b""
    error_line, recovery = result.stderr.decode().splitlines()
    error = json.loads(error_line)
    if fix is not None:
        assert recovery == f"board: {error['detail']} fix: {fix}"
    return error


@pytest.mark.parametrize(
    ("status", "code", "exit_code", "fix"),
    [
        (403, "forbidden", 5, "check your tailnet login and author name."),
        (404, "presence_expired", 3, cli.FIX_PRESENCE),
        (
            409,
            "undo_conflict",
            4,
            "read the board again; undo cannot overwrite later edits.",
        ),
        (
            409,
            "element_conflict",
            4,
            "read the board again and retry only if the edit still applies.",
        ),
        (
            409,
            "placement_conflict",
            4,
            "read the board again and retry only if the edit still applies.",
        ),
        (409, "cursor_ahead", 4, cli.FIX_CURSOR),
        (409, "cursor_pruned", 4, cli.FIX_CURSOR),
        (410, "board_trashed", 3, cli.FIX_TRASHED),
        (503, "database_busy", 6, "wait at least one second, then retry."),
        (422, "invalid_operation", 1, "correct the reported fields and retry."),
    ],
)
def test_errors_preserve_all_safe_fields(fake, status, code, exit_code, fix):
    _, _, reply, run = fake
    fields = {
        "changed": [{"id": "a", "current_revision": 2}],
        "conflicts": ["a"],
        "retryable": False,
        "candidate_envelope": {"x": 1},
        "current_cursor": 10,
    }
    reply({"code": code, "detail": "exact", **fields}, status=status)
    result = run(
        "undo", BID, "--presence", PID, "--operation", "edit", pre=("--as", "worker")
    )
    assert result.returncode == exit_code
    assert error_json(result, fix) == {
        "ok": False,
        "status": status,
        "code": code,
        "detail": "exact",
        **fields,
    }


def test_watch_sigint_exits_successfully(monkeypatch, tmp_path):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "board",
            "--server",
            "http://127.0.0.1:1",
            "--as",
            "worker",
            "watch",
            BID,
            "--presence",
            PID,
            "--after",
            "0",
        ],
    )
    monkeypatch.setattr(cli.Board, "open", interrupt)
    assert cli.main() == 0


def test_watch_fragmented_reconnect_keeps_only_completed_cursor_and_done(fake):
    _, records, reply, run = fake
    multiline = frame("delta", DELTA, 2, "\r\n").replace(
        b', "summary"', b',\r\ndata: "summary"'
    )
    data = (
        frame("snapshot", SNAP)
        + b": heartbeat\n\n"
        + multiline
        + frame("delta", DELTA, 3)[:-1]
    )
    reply([data[i : i + 7] for i in range(0, len(data), 7)], media="text/event-stream")
    reply(
        frame("snapshot", SNAP | {"cursor": 3})
        + frame("title", {"title": "renamed"})
        + frame("presence", REMOVE),
        media="text/event-stream",
    )
    result = run(
        "watch", BID, "--presence", PID, "--after", "1", pre=("--as", "worker")
    )
    assert result.returncode == 0, result.stderr
    output = list(map(json.loads, result.stdout.splitlines()))
    assert [t["event"] for t in output] == [
        "snapshot",
        "delta",
        "snapshot",
        "title",
        "presence",
    ]
    assert [t["id"] for t in output if "id" in t] == [2]
    assert [parse_qs(urlsplit(record[1]).query)["after"] for record in records] == [
        ["1"],
        ["2"],
    ]


@pytest.mark.parametrize(
    "malformed",
    [
        frame("unknown", DELTA, 2),
        frame("title", {"title": ""}),
        frame("title", {"title": "x"}, 2),
        frame("delta", DELTA),
        frame("delta", DELTA, "+2"),
        b"id: 2\n" + frame("delta", DELTA, 2),
        frame("delta", DELTA | {"summary": None}, 2),
        b"event: delta\nid: 2\ndata: \xff\n\n",
    ],
)
def test_watch_rejects_malformed_before_advancing(malformed):
    with pytest.raises(cli.Failure) as failure:
        list(cli.frames(io.BytesIO(frame("snapshot", SNAP) + malformed), 1))
    assert failure.value.exit_code == 6


def test_watch_budget_and_terminal_error(monkeypatch):
    now = 0
    delays = []

    def delay(seconds):
        nonlocal now
        now += seconds
        delays.append(seconds)

    monkeypatch.setattr(cli.time, "monotonic", lambda: now)
    monkeypatch.setattr(cli.time, "sleep", delay)

    class Response(io.BytesIO):
        headers = Message()

    Response.headers["Content-Type"] = "text/event-stream"

    class Host:
        def open(self, *args, **kwargs):
            return Response(frame("snapshot", SNAP) + b"event: bad\n\n")

    with pytest.raises(cli.Failure) as failure:
        cli.watch(Host(), PATH, PID, 1, lambda _: None)
    assert failure.value.exit_code == 6 and failure.value.fix == cli.FIX_PRESENCE
    assert delays[:5] == [0.25, 0.5, 1, 2, 4]
    assert sum(delays) < 45


@pytest.mark.parametrize(
    ("status", "code", "exit_code"),
    [
        (404, "presence_expired", 3),
        (409, "cursor_ahead", 4),
        (409, "cursor_pruned", 4),
        (409, "presence_attached", 4),
    ],
)
def test_watch_terminal_errors(fake, status, code, exit_code):
    _, records, reply, run = fake
    reply({"code": code, "detail": "terminal"}, status=status)
    result = run(
        "watch", BID, "--presence", PID, "--after", "1", pre=("--as", "worker")
    )
    assert result.returncode == exit_code
    assert error_json(result)["code"] == code
    assert len(records) == 1


def test_watch_ends_with_board_trashed_error_frame(fake):
    _, records, reply, run = fake
    trashed = {"status": 410, "code": "board_trashed", "detail": "in trash"}
    reply(
        frame("snapshot", SNAP) + frame("error", trashed),
        media="text/event-stream",
    )
    result = run(
        "watch", BID, "--presence", PID, "--after", "1", pre=("--as", "worker")
    )
    assert result.returncode == 3
    assert [json.loads(line)["event"] for line in result.stdout.splitlines()] == [
        "snapshot"
    ]
    error_line, recovery = result.stderr.decode().splitlines()
    assert json.loads(error_line) == {"ok": False, **trashed}
    assert recovery == f"board: in trash fix: {cli.FIX_TRASHED}"
    assert len(records) == 1
