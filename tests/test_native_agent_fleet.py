"""The zeta fleet client (NM-316): socket path refusal, typed error mapping, and
send idempotency (the `fleet_sends` row commits before zeta sees the send)."""

import json
import os
import shutil
import signal
import socketserver
import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest
from nm_core.config import data_dir
from nm_svc_agent import fleet

MACHINE = "a" * 32
ADDRESS = {
    "machine_id": MACHINE,
    "session_id": "s-orchestrator",
    "activation_id": "b" * 32,
    "execution_epoch": "c" * 32,
}
ITEM = {
    "session_id": "s-orchestrator",
    "name": "machine lead",
    "project_id": "p1",
    "role": "root",
    "surface": "tui",
    "cwd": "/work",
    "activated_at": "2026-12-31T00:00:00Z",
    "activation_id": ADDRESS["activation_id"],
    "address": ADDRESS,
}
FEATURES = ["fleet_read_v1", "fleet_send_v1", "ping"]


@pytest.fixture(autouse=True)
def deadline():
    def expired(*_):
        raise TimeoutError("test exceeded its hard deadline")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(30)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


class Serve:
    """A fake `zeta serve` on a private unix socket. `answer(method, params)`
    returns a result dict, raises `Refuse`, or returns `DROP` to hang up."""

    DROP = object()

    def __init__(self, path):
        self.path = path
        self.calls = []
        self.features = list(FEATURES)
        self.items = [ITEM]
        self.sends = {}
        self.on_send = None
        serve = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                for line in self.rfile:
                    frame = json.loads(line)
                    method, params = frame["method"], frame["params"]
                    serve.calls.append((method, params))
                    try:
                        result = serve.answer(method, params)
                    except Refuse as exc:
                        reply = {"error": exc.error}
                    else:
                        if result is Serve.DROP:
                            return
                        reply = {"result": result}
                    reply |= {"jsonrpc": "2.0", "id": frame["id"]}
                    self.wfile.write(json.dumps(reply).encode() + b"\n")

        self.server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def answer(self, method, params):
        if method == "hello":
            assert params["role"] == "fleet_controller"
            assert "session_id" not in params and "mcp_bindings" not in params
            upgrade = (
                {}
                if "fleet_send_v1" in self.features
                else {"storage_upgrade": {"unavailable_features": ["fleet_send_v1"]}}
            )
            return {
                "protocol_version": "1.2",
                "capabilities": {"features": self.features},
            } | upgrade
        if method == "fleet.list":
            return {"machine_id": MACHINE, "items": self.items, "next_cursor": None}
        if method == "fleet.brief":
            return {"machine_id": MACHINE, "board_status": "current", "children": []}
        if method == "fleet.send":
            if self.on_send:
                return self.on_send(params)
            key = params["operation_id"]
            stored = self.sends.setdefault(key, (params["target"], params["text"]))
            if stored != (params["target"], params["text"]):
                raise Refuse(-32005, "fleet_operation_conflict")
            return {
                "state": "accepted",
                "target": params["target"],
                "operation_id": key,
                "event_id": f"fleet:{key}",
            }
        raise Refuse(-32601, None)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Refuse(Exception):
    def __init__(self, code, data_code, message="refused"):
        super().__init__()
        self.error = {"code": code, "message": message}
        if data_code:
            self.error["data"] = {"code": data_code}


@pytest.fixture
def serve(monkeypatch):
    # A short private directory: unix socket paths are limited to 104 bytes.
    directory = Path(tempfile.mkdtemp(prefix="nmf", dir="/tmp"))
    path = directory / "serve.sock"
    monkeypatch.setenv(fleet.SOCKET_ENV, str(path))
    fleet.initialize()
    fake = Serve(path)
    try:
        yield fake
    finally:
        fake.close()
        shutil.rmtree(directory, ignore_errors=True)


def rows():
    with sqlite3.connect(data_dir() / "agent" / "agent.db") as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM fleet_sends ORDER BY rowid")]


def send(params, event_id="evt-1"):
    return fleet.ACTIONS[fleet.SEND].prepare(params).run(event_id)


def test_send_commits_its_row_before_zeta_sees_it_and_a_repeat_reuses_it(serve):
    seen = []

    def accept(params):
        # The row is already committed when the send arrives.
        seen.append([(r["operation_id"], r["state"]) for r in rows()])
        serve.on_send = None
        return serve.answer("fleet.send", params)

    serve.on_send = accept
    first = send({"session_id": "s-orchestrator", "text": "please rebase NM-1"})
    assert first["state"] == "accepted" and first["operation_id"].startswith("nm-")
    assert seen == [[(first["operation_id"], "pending")]]
    again = send({"session_id": "s-orchestrator", "text": "please rebase NM-1"})
    assert again["operation_id"] == first["operation_id"]
    other = send({"session_id": "s-orchestrator", "text": "another ask"})
    assert other["operation_id"] != first["operation_id"]
    stored = rows()
    assert [r["state"] for r in stored] == ["accepted", "accepted"]
    assert stored[0]["event_id"] == "evt-1"
    assert json.loads(stored[0]["address"]) == ADDRESS
    assert "please rebase" not in json.dumps(stored)
    sent = [p for m, p in serve.calls if m == "fleet.send"]
    assert sent[0]["on_behalf_of"] == {"label": "neenmachine agent"}
    assert sent[0]["target"] == ADDRESS


def test_lost_reply_is_unknown_and_the_repeat_keeps_its_address(serve):
    serve.on_send = lambda params: Serve.DROP
    lost = send({"session_id": "s-orchestrator", "text": "deploy"})
    assert lost["error"] == "outcome_unknown"
    assert rows()[0]["state"] == "unknown"
    # The root restarted: the list now shows a new activation.
    moved = ADDRESS | {"activation_id": "d" * 32}
    serve.items = [ITEM | {"address": moved}]
    serve.on_send = None
    settled = send({"session_id": "s-orchestrator", "text": "deploy"})
    assert settled["state"] == "accepted"
    assert settled["operation_id"] == rows()[0]["operation_id"]
    assert settled["target"] == ADDRESS
    assert len(rows()) == 1


@pytest.mark.parametrize(
    "zeta_code",
    ["fleet_target_offline", "fleet_spool_full", "fleet_operation_conflict"],
)
def test_zeta_refusals_map_to_typed_codes(serve, zeta_code):
    def refuse(params):
        raise Refuse(-32005, zeta_code)

    serve.on_send = refuse
    result = send({"session_id": "s-orchestrator", "text": "x"})
    assert result["error"] == zeta_code
    assert rows()[0]["state"] == "failed" and rows()[0]["error_code"] == zeta_code


def test_refused_send_is_retried_fresh_with_the_same_operation(serve):
    def refuse(params):
        raise Refuse(-32005, "fleet_target_offline")

    serve.on_send = refuse
    assert send({"session_id": "s-orchestrator", "text": "x"})["error"] == (
        "fleet_target_offline"
    )
    moved = ADDRESS | {"activation_id": "d" * 32}
    serve.items = [ITEM | {"address": moved}]
    serve.on_send = None
    result = send({"session_id": "s-orchestrator", "text": "x"})
    assert result["state"] == "accepted" and result["target"] == moved
    assert result["operation_id"] == rows()[0]["operation_id"] and len(rows()) == 1


def test_remote_root_and_missing_session_never_record_a_send(serve):
    remote = send({"address": ADDRESS | {"machine_id": "e" * 32}, "text": "x"})
    assert remote["error"] == "fleet_remote_root" and "relay" in remote["detail"]
    missing = send({"session_id": "s-gone", "text": "x"})
    assert missing["error"] == "session_not_found"
    assert rows() == []
    assert not [m for m, _ in serve.calls if m == "fleet.send"]


def test_old_serve_and_read_only_home(serve):
    serve.features = ["fleet_read_v1", "ping"]
    result = send({"session_id": "s-orchestrator", "text": "x"})
    assert result["error"] == "fleet_send_unavailable"
    assert "storage-format advance" in result["detail"]
    assert rows() == []
    listed = fleet.QUERIES[fleet.LIST].run({})
    assert listed["machine_id"] == MACHINE and listed["items"][0]["address"] == ADDRESS
    assert fleet.status()["state"] == "read_only"

    def old(method, params):
        raise Refuse(-32602, None, "role must be 'controller' or 'observer'")

    serve.answer = old
    assert fleet.QUERIES[fleet.LIST].run({})["error"] == "fleet_unavailable"
    assert fleet.status()["state"] == "unavailable"


def test_text_is_checked_before_anything_runs(serve):
    for text, code in (("  ", "empty_text"), ("a\x00b", "unsupported_control")):
        with pytest.raises(fleet.RegistryError) as raised:
            fleet.ACTIONS[fleet.SEND].prepare({"session_id": "s", "text": text})
        assert raised.value.code == code
    with pytest.raises(fleet.RegistryError) as raised:
        fleet.ACTIONS[fleet.SEND].prepare({"session_id": "s", "text": "é" * 4097})
    assert raised.value.code == "text_too_long"
    assert serve.calls == []


def test_socket_path_refuses_symlinks_and_other_owners(serve, monkeypatch):
    link = serve.path.parent / "link.sock"
    link.symlink_to(serve.path)
    monkeypatch.setenv(fleet.SOCKET_ENV, str(link))
    result = fleet.QUERIES[fleet.LIST].run({})
    assert result == {
        "error": "fleet_unavailable",
        "detail": "socket path is a symlink",
    }
    monkeypatch.setenv(fleet.SOCKET_ENV, str(serve.path))
    other = os.getuid() + 1
    monkeypatch.setattr(fleet.os, "getuid", lambda: other)
    result = fleet.QUERIES[fleet.LIST].run({})
    assert result["detail"] == "socket is not owned by this user"
    assert serve.calls == []
