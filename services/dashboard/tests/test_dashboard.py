import socket
import sqlite3
from contextlib import closing

from nm_core.db import connect
from nm_svc_dashboard.app import last_runs, probe


def test_last_runs_never_crashes(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    assert last_runs("missing") == {}, "a missing DB means never run"

    with closing(connect("empty")):
        pass
    assert last_runs("empty") == {}, "a missing schedule_runs table means never run"

    # A live WAL writer, as the service scheduler keeps it open.
    with closing(connect("live")) as writer:
        writer.execute(
            "CREATE TABLE schedule_runs (name TEXT PRIMARY KEY, last_run_at TEXT, status TEXT)"
        )
        with writer:
            writer.execute(
                "INSERT INTO schedule_runs VALUES ('morning', '2026-11-30T08:00:00+00:00', 'ok')"
            )
        assert last_runs("live") == {"morning": ("2026-11-30T08:00:00+00:00", "ok")}

    (tmp_path / "locked").mkdir()
    with closing(sqlite3.connect(tmp_path / "locked" / "locked.db")) as holder:
        holder.execute("CREATE TABLE schedule_runs (name, last_run_at, status)")
        holder.execute("BEGIN EXCLUSIVE")
        assert last_runs("locked") is None, "a locked DB is unreadable, not an error"


def test_probe_reports_down_on_timeout_and_refusal():
    with socket.create_server(("127.0.0.1", 0)) as server:
        # The kernel completes the handshake from the backlog; nothing ever replies.
        port = server.getsockname()[1]
        result = probe(port, "/healthz", timeout=0.2)
    assert result == {"state": "down", "latency_ms": None, "detail": "timed out"}
    assert probe(port, "/healthz", timeout=0.2)["state"] == "down"
