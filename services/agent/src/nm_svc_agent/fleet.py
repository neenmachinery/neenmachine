"""The zeta fleet plane of the operator's own zeta home (NM-316).

`nm_query` `fleet.list` and `fleet.brief` and `nm_write` `fleet.send` reach the
orchestrator roots of `~/.zeta` through that home's own `zeta serve` socket.
Neenmachine is only a client: it never starts a zeta process on that home. It
connects as `role: "fleet_controller"` (no controller slot, no session), one
short connection per call with a hard deadline, and closes it after.

A send commits its `fleet_sends` row in agent.db before zeta sees it, so a
retry of the same turn, target, and text reuses the operation id (and the
address it was sent to) and zeta answers with its stored receipt.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import stat
import time
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nm_core.db import connect, transaction

from .registry import RegistryError

LIST, BRIEF, SEND = "fleet.list", "fleet.brief", "fleet.send"
SOCKET_ENV = "NM_AGENT_FLEET_SOCKET"
READ, WRITE_FEATURE = "fleet_read_v1", "fleet_send_v1"
HELLO = {
    "protocol_version": "1.2",
    "role": "fleet_controller",
    "features": [READ, WRITE_FEATURE, "ping"],
}
DEADLINE = 10.0
STATUS_DEADLINE = 0.5
MAX_LINE = 2**20
MAX_ITEMS = 500
MAX_PAGES = 40
PAGE = 200
BRIEF_RETRIES = 3
MAX_TEXT_BYTES = 8192
LABEL = "neenmachine agent"
# zeta's typed fleet refusals, passed through by their `data.code`.
REMOTE_CODES = frozenset(
    {
        "fleet_target_offline",
        "fleet_operation_conflict",
        "fleet_spool_full",
        "fleet_remote_root",
        "session_not_found",
        "session_out_of_scope",
    }
)
# A refusal that accepted nothing: a repeat of the same turn may try again
# with a freshly resolved address.
FINAL_REFUSALS = frozenset(
    {
        "fleet_target_offline",
        "fleet_spool_full",
        "fleet_remote_root",
        "session_not_found",
        "session_out_of_scope",
    }
)
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_FILTER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_CURSOR_MAX = 4096

SCHEMA_TABLE = """
CREATE TABLE IF NOT EXISTS fleet_sends (
    operation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    address TEXT NOT NULL,
    text_sha256 TEXT NOT NULL,
    event_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'accepted', 'failed', 'unknown')),
    error_code TEXT,
    fleet_event_id TEXT
)
"""
SCHEMA_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS fleet_sends_repeat
ON fleet_sends(event_id, session_id, text_sha256) WHERE event_id IS NOT NULL
"""


class FleetError(Exception):
    def __init__(self, code: str, detail: str | None = None, *, sent=False):
        super().__init__(code)
        self.code = code
        self.detail = detail
        # The request was written before the failure: zeta may have run it.
        self.sent = sent

    def value(self) -> dict[str, Any]:
        detail = self.detail
        if self.code == "fleet_remote_root":
            detail = "the root is on another machine: use relay"
        value: dict[str, Any] = {"error": self.code}
        if detail:
            value["detail"] = detail
        return value


def initialize() -> None:
    """Create `fleet_sends` in agent.db (idempotent, additive)."""
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(SCHEMA_TABLE)
        db.execute(SCHEMA_INDEX)


def socket_path() -> Path:
    configured = os.environ.get(SOCKET_ENV, "").strip()
    return Path(configured) if configured else Path.home() / ".zeta/run/serve.sock"


def _checked(path: Path) -> Path:
    """Refuse a socket path that is not ours: relative, a symlink, not a socket,
    or owned (or its directory owned or writable) by another user."""
    if not path.is_absolute():
        raise FleetError("fleet_unavailable", "socket path is not absolute")
    try:
        info = path.lstat()
        parent = path.parent.lstat()
    except FileNotFoundError:
        raise FleetError("fleet_unavailable", "no zeta serve socket") from None
    except OSError:
        raise FleetError("fleet_unavailable", "socket is unreadable") from None
    uid = os.getuid()
    if stat.S_ISLNK(info.st_mode) or stat.S_ISLNK(parent.st_mode):
        raise FleetError("fleet_unavailable", "socket path is a symlink")
    if not stat.S_ISSOCK(info.st_mode):
        raise FleetError("fleet_unavailable", "socket path is not a socket")
    if info.st_uid != uid or parent.st_uid != uid:
        raise FleetError("fleet_unavailable", "socket is not owned by this user")
    if stat.S_IMODE(parent.st_mode) & 0o022:
        raise FleetError("fleet_unavailable", "socket directory is writable by others")
    return path


class _Connection:
    """One blocking newline-JSON connection, closed by the caller."""

    def __init__(self, path: Path, deadline: float):
        self.deadline = deadline
        self.buffer = b""
        self.number = 0
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.sock.settimeout(self._left())
            self.sock.connect(str(path))
        except TimeoutError:
            self.sock.close()
            raise FleetError("timeout", "zeta serve did not answer in time") from None
        except OSError:
            self.sock.close()
            raise FleetError(
                "fleet_unavailable", "zeta serve refused the connection"
            ) from None
        self.features: frozenset[str] = frozenset()
        self.unavailable: frozenset[str] = frozenset()

    def _left(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise FleetError("timeout", "zeta serve did not answer in time")
        return left

    def close(self) -> None:
        self.sock.close()

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.number += 1
        number = self.number
        frame = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
        sent = False
        try:
            self.sock.settimeout(self._left())
            sent = True
            self.sock.sendall(json.dumps(frame).encode() + b"\n")
            while True:
                reply = self._frame()
                if reply.get("id") == number:
                    break
        except FleetError as exc:
            exc.sent = sent
            raise
        except TimeoutError:
            raise FleetError(
                "timeout", "zeta serve did not answer in time", sent=sent
            ) from None
        except OSError:
            raise FleetError(
                "fleet_unavailable", "zeta serve disconnected", sent=sent
            ) from None
        if "error" in reply:
            raise _refusal(reply["error"])
        result = reply.get("result")
        if not isinstance(result, dict):
            raise FleetError("fleet_unavailable", "invalid zeta serve reply")
        return result

    def _frame(self) -> dict[str, Any]:
        while b"\n" not in self.buffer:
            if len(self.buffer) > MAX_LINE:
                raise FleetError("fleet_unavailable", "zeta serve reply is too large")
            self.sock.settimeout(self._left())
            chunk = self.sock.recv(65536)
            if not chunk:
                raise FleetError("fleet_unavailable", "zeta serve disconnected")
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\n", 1)
        try:
            frame = json.loads(line)
        except ValueError:
            raise FleetError("fleet_unavailable", "invalid zeta serve reply") from None
        if not isinstance(frame, dict):
            raise FleetError("fleet_unavailable", "invalid zeta serve reply")
        return frame

    def hello(self) -> None:
        try:
            info = self.call("hello", HELLO)
        except FleetError as exc:
            if exc.code in ("timeout",):
                raise
            raise FleetError(
                "fleet_unavailable",
                "zeta serve refused the fleet_controller hello (it may predate the fleet plane)",
            ) from None
        caps = info.get("capabilities")
        features = caps.get("features") if isinstance(caps, dict) else None
        if not isinstance(features, list):
            raise FleetError("fleet_unavailable", "zeta serve sent no capabilities")
        self.features = frozenset(f for f in features if isinstance(f, str))
        upgrade = info.get("storage_upgrade")
        missing = (
            upgrade.get("unavailable_features") if isinstance(upgrade, dict) else None
        )
        self.unavailable = frozenset(
            f
            for f in (missing if isinstance(missing, list) else ())
            if isinstance(f, str)
        )
        if READ not in self.features:
            raise FleetError("fleet_unavailable", "zeta serve lacks fleet_read_v1")

    def require_send(self) -> None:
        if WRITE_FEATURE in self.features:
            return
        raise FleetError(
            "fleet_send_unavailable",
            "the zeta home needs a storage-format advance for fleet_send_v1"
            if WRITE_FEATURE in self.unavailable
            else "zeta serve lacks fleet_send_v1",
        )


def _refusal(error: Any) -> FleetError:
    error = error if isinstance(error, dict) else {}
    number = error.get("code")
    data = error.get("data")
    code = data.get("code") if isinstance(data, dict) else None
    if code in REMOTE_CODES:
        return FleetError(code)
    if number == -32601:
        return FleetError(
            "fleet_unavailable", "zeta serve does not offer this fleet method"
        )
    return FleetError(
        "fleet_refused",
        f"zeta serve refused the call (code {number if type(number) is int else '?'}"
        + (f", {code}" if isinstance(code, str) and _FILTER.match(code) else "")
        + ")",
    )


def _open(deadline: float = DEADLINE) -> _Connection:
    end = time.monotonic() + deadline
    connection = _Connection(_checked(socket_path()), end)
    try:
        connection.hello()
    except BaseException:
        connection.close()
        raise
    return connection


def status() -> dict[str, str]:
    """One bounded hello: `ready` (read and send), `read_only`, or `unavailable`."""
    try:
        with closing(_open(STATUS_DEADLINE)) as connection:
            connection.require_send()
    except FleetError as exc:
        if exc.code == "fleet_send_unavailable":
            return {"state": "read_only", "reason": exc.detail or exc.code}
        return {"state": "unavailable", "reason": exc.detail or exc.code}
    return {"state": "ready", "reason": "ok"}


# Validation


def _issue(path: str, message: str):
    return [{"path": path[:96], "message": message[:160]}]


def _invalid(name: str, path: str, message: str) -> RegistryError:
    return RegistryError("invalid_params", name, _issue(path, message))


def _params(name: str, params: Any, allowed: set[str]) -> dict[str, Any]:
    if type(params) is not dict:
        raise _invalid(name, "params", "params must be an object")
    extra = sorted(set(params) - allowed)
    if extra:
        raise _invalid(name, f"params.{extra[0]}", "unknown field")
    return params


def _address(name: str, value: Any) -> dict[str, str]:
    keys = {"machine_id", "session_id", "activation_id", "execution_epoch"}
    if type(value) is not dict or set(value) != keys:
        raise _invalid(name, "params.address", f"address has exactly {sorted(keys)}")
    for key in sorted(keys):
        item = value[key]
        pattern = _SESSION if key == "session_id" else _HEX32
        if type(item) is not str or not pattern.match(item):
            raise _invalid(name, f"params.address.{key}", "malformed address field")
    return {key: value[key] for key in sorted(keys)}


def _target(name: str, params: dict[str, Any]) -> tuple[str | None, dict | None]:
    has_session, has_address = "session_id" in params, "address" in params
    if has_session == has_address:
        raise _invalid(name, "params", "give exactly one of session_id or address")
    if has_address:
        return None, _address(name, params["address"])
    session = params["session_id"]
    if type(session) is not str or not _SESSION.match(session):
        raise _invalid(name, "params.session_id", "malformed session_id")
    return session, None


def _filter(name: str, params: dict[str, Any], key: str) -> str | None:
    value = params.get(key)
    if value is None:
        return None
    if type(value) is not str or not _FILTER.match(value):
        raise _invalid(name, f"params.{key}", f"malformed {key}")
    return value


def text_refusal(text: Any) -> str | None:
    if type(text) is not str or not text.strip():
        return "empty_text"
    if "\x00" in text:
        return "unsupported_control"
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return "unsupported_control"
    return "text_too_long" if size > MAX_TEXT_BYTES else None


# Reads


def _list(connection: _Connection, project_id=None, role=None) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    machine = None
    cursor = None
    truncated = False
    for _ in range(MAX_PAGES):
        page = connection.call(
            "fleet.list",
            {"limit": PAGE, "cursor": cursor, "project_id": project_id, "role": role},
        )
        machine = page.get("machine_id") if machine is None else machine
        for item in page.get("items") or ():
            if isinstance(item, dict):
                items.append(
                    {
                        key: item.get(key)
                        for key in (
                            "session_id",
                            "name",
                            "project_id",
                            "role",
                            "surface",
                            "cwd",
                            "activated_at",
                            "address",
                        )
                    }
                )
        cursor = page.get("next_cursor")
        if cursor is None:
            break
        if len(items) >= MAX_ITEMS:
            truncated = True
            break
    else:
        truncated = True
    result = {"machine_id": machine, "items": items[:MAX_ITEMS]}
    if truncated or len(items) > MAX_ITEMS:
        result["truncated"] = True
    return result


def _resolve(connection: _Connection, session_id: str) -> tuple[str, dict | None]:
    """The machine id and the session's live address (None when not listed)."""
    listing = _list(connection)
    for item in listing["items"]:
        if item["session_id"] == session_id and isinstance(item["address"], dict):
            return listing["machine_id"], item["address"]
    return listing["machine_id"], None


@dataclass(frozen=True)
class Query:
    name: str
    DESCRIPTION: str
    SCHEMA: dict[str, Any]
    _run: Any = field(repr=False)

    def run(self, params: Any) -> dict[str, Any]:
        prepared = self._run(params)
        try:
            with closing(_open()) as connection:
                return prepared(connection)
        except FleetError as exc:
            return exc.value()


def _list_query(params):
    params = _params(LIST, params, {"project_id", "role"})
    project, role = _filter(LIST, params, "project_id"), _filter(LIST, params, "role")
    return lambda connection: _list(connection, project, role)


def _brief_query(params):
    params = _params(BRIEF, params, {"session_id", "address", "cursor", "limit"})
    session, address = _target(BRIEF, params)
    cursor = params.get("cursor")
    if cursor is not None and (type(cursor) is not str or len(cursor) > _CURSOR_MAX):
        raise _invalid(BRIEF, "params.cursor", "cursor is the previous next_cursor")
    limit = params.get("limit", 32)
    if type(limit) is not int or not 1 <= limit <= 32:
        raise _invalid(BRIEF, "params.limit", "limit is 1 to 32")

    def run(connection):
        root = address
        if root is None:
            _, root = _resolve(connection, session)
            if root is None:
                raise FleetError(
                    "session_not_found",
                    "no live fleet root has this session_id; pass an address from fleet.list",
                )
        request = {"root": root, "limit": limit, "cursor": cursor}
        brief = connection.call("fleet.brief", request)
        # A first page waits only briefly for the board; read again on contention.
        for _ in range(BRIEF_RETRIES if cursor is None else 0):
            if brief.get("board_status") != "partial":
                break
            time.sleep(0.2)
            brief = connection.call("fleet.brief", request)
        return brief

    return run


_ADDRESS_SCHEMA = {
    "type": "object",
    "description": "The exact address from fleet.list.",
    "properties": {
        key: {"type": "string"}
        for key in ("machine_id", "session_id", "activation_id", "execution_epoch")
    },
    "required": ["activation_id", "execution_epoch", "machine_id", "session_id"],
    "additionalProperties": False,
}
_SESSION_SCHEMA = {
    "type": "string",
    "description": "A full session_id from fleet.list; the host resolves its live address.",
}

QUERIES = {
    LIST: Query(
        LIST,
        "List the live zeta orchestrator roots of the operator's own zeta home on this host "
        "(the zeta fleet): session_id, name, project_id, role, surface, cwd, activated_at, "
        "and address. Optional exact project_id or role filter. Read-only.",
        {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "role": {"type": "string"},
            },
            "additionalProperties": False,
        },
        _list_query,
    ),
    BRIEF: Query(
        BRIEF,
        "Read one fleet root's status as data: its child runs (state, progress detail, "
        "questions, holds, issues, PR CI), open attention counts, and board_status. Give a "
        "session_id or an address from fleet.list. Page with cursor while next_cursor is set; "
        "board_status partial means read again from the first page. Read-only; no model call.",
        {
            "type": "object",
            "properties": {
                "session_id": _SESSION_SCHEMA,
                "address": _ADDRESS_SCHEMA,
                "cursor": {"type": ["string", "null"]},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 32,
                    "default": 32,
                },
            },
            "additionalProperties": False,
        },
        _brief_query,
    ),
}


# Send


def _now() -> str:
    from .conversations import now

    return now()


def _claim(
    session: str | None, address: dict | None, digest: str, event_id: str | None
) -> tuple[str, dict | None, bool]:
    """The operation id for this send: a stored one for a repeat of the same
    turn, session, and text, else a new one. Returns (operation_id, the stored
    address to reuse or None, whether the address must be resolved again)."""
    key_session = session or (address or {}).get("session_id")
    if event_id is not None:
        with closing(connect("agent")) as db, transaction(db):
            row = db.execute(
                "SELECT operation_id, address, state, error_code FROM fleet_sends "
                "WHERE event_id=? AND session_id=? AND text_sha256=?",
                (event_id, key_session, digest),
            ).fetchone()
        if row is not None:
            stored = json.loads(row["address"])
            fresh = row["state"] == "failed" and row["error_code"] in FINAL_REFUSALS
            return row["operation_id"], None if fresh else stored, fresh
    return f"nm-{uuid.uuid4().hex}", None, True


def _record(operation_id, session_id, address, digest, event_id) -> None:
    """Commit the pending row (or re-arm a repeat's) before zeta sees the send."""
    at = _now()
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(
            """INSERT INTO fleet_sends (operation_id, session_id, address, text_sha256,
                event_id, created_at, updated_at, state)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
            ON CONFLICT(operation_id) DO UPDATE SET address=excluded.address,
                updated_at=excluded.updated_at, state='pending', error_code=NULL""",
            (
                operation_id,
                session_id,
                json.dumps(address, sort_keys=True),
                digest,
                event_id,
                at,
                at,
            ),
        )


def _settle(operation_id, state, error_code=None, fleet_event_id=None) -> None:
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(
            "UPDATE fleet_sends SET state=?, error_code=?, fleet_event_id=COALESCE(?, "
            "fleet_event_id), updated_at=? WHERE operation_id=?",
            (state, error_code, fleet_event_id, _now(), operation_id),
        )


@dataclass(frozen=True)
class FleetWrite:
    """A validated `fleet.send`; `run(event_id)` is the effect."""

    name: str
    read_after: str
    summary: str
    session_id: str | None
    address: dict | None
    text: str

    def run(self, event_id: str | None = None) -> dict[str, Any]:
        digest = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
        operation_id = None
        try:
            with closing(_open()) as connection:
                connection.require_send()
                operation_id, target, fresh = _claim(
                    self.session_id, self.address, digest, event_id
                )
                if fresh:
                    target = self._live(connection)
                _record(operation_id, target["session_id"], target, digest, event_id)
                receipt = connection.call(
                    "fleet.send",
                    {
                        "target": target,
                        "operation_id": operation_id,
                        "text": self.text,
                        "on_behalf_of": {"label": LABEL},
                    },
                )
        except FleetError as exc:
            if operation_id is not None and _pending(operation_id):
                if exc.sent:
                    _settle(operation_id, "unknown", exc.code)
                    return {
                        "error": "outcome_unknown",
                        "detail": "the send may have been accepted; send the same text "
                        "again in this turn to settle it with the same operation id",
                        "operation_id": operation_id,
                    }
                _settle(operation_id, "failed", exc.code)
            return exc.value()
        fleet_event = receipt.get("event_id")
        fleet_event = fleet_event if isinstance(fleet_event, str) else None
        _settle(operation_id, "accepted", None, fleet_event)
        return {
            "state": "accepted",
            "operation_id": operation_id,
            "event_id": fleet_event,
            "target": target,
        }

    def _live(self, connection: _Connection) -> dict[str, str]:
        session = self.session_id or self.address["session_id"]
        machine, live = _resolve(connection, session)
        if self.address is not None and self.address["machine_id"] != machine:
            raise FleetError("fleet_remote_root")
        if live is None:
            raise FleetError(
                "session_not_found" if self.address is None else "fleet_target_offline",
                "no live fleet root has this session_id",
            )
        return live


def _pending(operation_id: str) -> bool:
    with closing(connect("agent")) as db, transaction(db):
        row = db.execute(
            "SELECT state FROM fleet_sends WHERE operation_id=?", (operation_id,)
        ).fetchone()
    return row is not None and row["state"] == "pending"


def _prepare_send(params: Any) -> FleetWrite:
    params = _params(SEND, params, {"session_id", "address", "text"})
    session, address = _target(SEND, params)
    if "text" not in params:
        raise _invalid(SEND, "params.text", "text is required")
    text = params["text"]
    if code := text_refusal(text):
        raise RegistryError(code, SEND)
    return FleetWrite(
        SEND,
        LIST,
        f"Send work to a zeta fleet root ({SEND})",
        session,
        address,
        text,
    )


@dataclass(frozen=True)
class Action:
    prepare: Any
    DESCRIPTION: str
    SCHEMA: dict


ACTIONS = {
    SEND: Action(
        _prepare_send,
        "Send a self-contained message (work, a question, or an answer) to a zeta "
        "orchestrator root on this host. Give a session_id or an address from fleet.list; "
        "the host resolves the live address. It arrives as information with fleet "
        "provenance (from fleet_controller, on behalf of the neenmachine agent), never as "
        "the operator. text: non-blank, at most 8192 UTF-8 bytes. Returns an acceptance "
        "receipt, not a reply: read progress with fleet.brief.",
        {
            "type": "object",
            "properties": {
                "session_id": _SESSION_SCHEMA,
                "address": _ADDRESS_SCHEMA,
                "text": {"type": "string", "minLength": 1},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    ),
}
