"""mcp.db: clients and keys, grants, the catalog cache, and the call audit."""

import json
import logging
import secrets
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from time import time
from uuid import uuid4

from nm_core.db import connect, transaction

_LOG = logging.getLogger("nm_core.mcp")

CODE_TTL = 300
AUDIT_DAYS = 90
ALL = "*"
CLASSES = ("read", "write")

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, loopback INTEGER NOT NULL,
    secret BLOB UNIQUE, login TEXT,
    created_at REAL NOT NULL, enrolled_at REAL, last_used_at REAL, revoked_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS live_client_name ON clients(name)
    WHERE revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS enrollment_codes (
    secret BLOB PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS grants (
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    server TEXT NOT NULL, class TEXT NOT NULL CHECK (class IN ('read', 'write')),
    PRIMARY KEY (client_id, server)
);
CREATE TABLE IF NOT EXISTS catalog (
    server TEXT PRIMARY KEY, tools_json TEXT NOT NULL, version INTEGER NOT NULL,
    built_at REAL, checked_at REAL NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
    client_id TEXT NOT NULL, server TEXT NOT NULL, tool TEXT NOT NULL,
    class TEXT NOT NULL, outcome TEXT NOT NULL, ms INTEGER NOT NULL,
    bytes_in INTEGER NOT NULL, bytes_out INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS calls_at ON calls(at);
"""


class StoreError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


class KeyRefused(StoreError):
    """A key of a revoked client (its id) or of no client (None): a 401."""

    def __init__(self, client_id: str | None):
        super().__init__(401, "unauthorized")
        self.client_id = client_id


def digest(secret: str) -> bytes:
    return sha256(secret.encode("utf-8")).digest()


def _iso(value):
    return (
        None
        if value is None
        else datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")
    )


class Store:
    def __init__(self, clock=time):
        self.clock = clock

    @contextmanager
    def _db(self, *, write=False):
        with closing(connect("mcp")) as db, transaction(db, write=write):
            yield db, self.clock()

    def initialize(self):
        with closing(connect("mcp")) as db:
            db.executescript(SCHEMA)
        self._fold_account_grants()
        self.prune()

    def _fold_account_grants(self) -> None:
        """Grants name `*` or a definition only. Fold each stored per-account key
        (`<definition>_<slug>`) into its definition without widening anything: the
        narrowest class wins, and a definition with no grant of its own gets one only
        when it is not wider than the client's `*` (else the key is dropped and the
        account falls back to `*`, which is narrower)."""
        rank = {None: -1, "read": 0, "write": 1}
        folded = dropped = 0
        with self._db(write=True) as (db, _):
            rows = db.execute("SELECT client_id, server, class FROM grants").fetchall()
            by_client: dict[str, dict[str, str]] = {}
            for row in rows:
                by_client.setdefault(row["client_id"], {})[row["server"]] = row["class"]
            for client_id, grants in by_client.items():
                narrowest: dict[str, str] = {}
                for key, kind in grants.items():
                    if "_" not in key:
                        continue
                    definition = key.split("_", 1)[0]
                    held = narrowest.get(definition, kind)
                    narrowest[definition] = min(held, kind, key=rank.__getitem__)
                    db.execute(
                        "DELETE FROM grants WHERE client_id = ? AND server = ?",
                        (client_id, key),
                    )
                for definition, kind in narrowest.items():
                    own = grants.get(definition)
                    if own is not None:
                        kind = min(own, kind, key=rank.__getitem__)
                    elif rank[kind] > rank[grants.get(ALL)]:
                        dropped += 1
                        continue
                    db.execute(
                        "INSERT INTO grants (client_id, server, class) VALUES (?, ?, ?) "
                        "ON CONFLICT (client_id, server) DO UPDATE SET class = excluded.class",
                        (client_id, definition, kind),
                    )
                    folded += 1
        if folded or dropped:
            _LOG.info(
                "mcp grants folded to definitions: %d, dropped: %d", folded, dropped
            )

    def prune(self) -> int:
        with self._db(write=True) as (db, now):
            db.execute("DELETE FROM enrollment_codes WHERE expires_at <= ?", (now,))
            return db.execute(
                "DELETE FROM calls WHERE at < ?", (now - AUDIT_DAYS * 86400,)
            ).rowcount

    # clients and keys

    def create_client(self, name: str, loopback: bool) -> dict:
        client_id = uuid4().hex
        with self._db(write=True) as (db, now):
            if db.execute(
                "SELECT 1 FROM clients WHERE name = ? AND revoked_at IS NULL", (name,)
            ).fetchone():
                raise StoreError(409, "client_name_in_use")
            db.execute(
                "INSERT INTO clients (id, name, loopback, created_at) VALUES (?, ?, ?, ?)",
                (client_id, name, int(loopback), now),
            )
            db.execute(
                "INSERT INTO grants (client_id, server, class) VALUES (?, ?, 'write')",
                (client_id, ALL),
            )
        return {**self.client(client_id), **self.issue_code(client_id)}

    def issue_code(self, client_id: str) -> dict:
        code = secrets.token_urlsafe(16)
        with self._db(write=True) as (db, now):
            if not db.execute(
                "SELECT 1 FROM clients WHERE id = ? AND revoked_at IS NULL",
                (client_id,),
            ).fetchone():
                raise StoreError(404, "client_not_found")
            db.execute(
                "INSERT INTO enrollment_codes (secret, client_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (digest(code), client_id, now, now + CODE_TTL),
            )
        return {"code": code, "code_expires_at": _iso(now + CODE_TTL)}

    def enroll(self, code: str, name: str, login: str | None, via_gateway: bool):
        """Consume one code; bind the caller's login; return the key once."""
        key = secrets.token_urlsafe(32)
        with self._db(write=True) as (db, now):
            row = db.execute(
                "DELETE FROM enrollment_codes WHERE secret = ? AND expires_at > ? "
                "RETURNING client_id",
                (digest(code), now),
            ).fetchone()
            client = (
                row
                and db.execute(
                    "SELECT id, name, loopback FROM clients "
                    "WHERE id = ? AND revoked_at IS NULL",
                    (row["client_id"],),
                ).fetchone()
            )
            if not client or client["name"] != name:
                raise StoreError(401, "unauthorized")
            if client["loopback"]:
                if via_gateway:
                    raise StoreError(401, "unauthorized")
            elif not via_gateway or not login:
                raise StoreError(401, "unauthorized")
            db.execute(
                "UPDATE clients SET secret = ?, login = ?, enrolled_at = ? WHERE id = ?",
                (digest(key), None if client["loopback"] else login, now, client["id"]),
            )
            db.execute(
                "DELETE FROM enrollment_codes WHERE client_id = ?", (client["id"],)
            )
        return {"client_id": client["id"], "name": name, "key": key}

    def authenticate(self, key: str, login: str | None, via_gateway: bool) -> dict:
        """The live client for a key and its grants, else 401."""
        with self._db(write=True) as (db, now):
            client = db.execute(
                "SELECT id, name, loopback, login, revoked_at FROM clients "
                "WHERE secret = ?",
                (digest(key),),
            ).fetchone()
            if client is None:
                raise KeyRefused(None)
            if client["revoked_at"] is not None:
                raise KeyRefused(client["id"])
            if client["loopback"]:
                if via_gateway:
                    raise StoreError(401, "unauthorized")
            elif not via_gateway or login is None or login != client["login"]:
                raise StoreError(401, "unauthorized")
            db.execute(
                "UPDATE clients SET last_used_at = ? WHERE id = ?", (now, client["id"])
            )
            grants = {
                row["server"]: row["class"]
                for row in db.execute(
                    "SELECT server, class FROM grants WHERE client_id = ?",
                    (client["id"],),
                )
            }
        return {"id": client["id"], "name": client["name"], "grants": grants}

    def revoke(self, client_id: str) -> None:
        with self._db(write=True) as (db, now):
            changed = db.execute(
                "UPDATE clients SET revoked_at = coalesce(revoked_at, ?) WHERE id = ?",
                (now, client_id),
            )
            if not changed.rowcount:
                raise StoreError(404, "client_not_found")
            db.execute("DELETE FROM enrollment_codes WHERE client_id = ?", (client_id,))

    def set_grants(self, client_id: str, grants: dict[str, str]) -> dict:
        with self._db(write=True) as (db, _):
            if not db.execute(
                "SELECT 1 FROM clients WHERE id = ? AND revoked_at IS NULL",
                (client_id,),
            ).fetchone():
                raise StoreError(404, "client_not_found")
            db.execute("DELETE FROM grants WHERE client_id = ?", (client_id,))
            db.executemany(
                "INSERT INTO grants (client_id, server, class) VALUES (?, ?, ?)",
                [(client_id, server, kind) for server, kind in sorted(grants.items())],
            )
        return self.client(client_id)

    def client(self, client_id: str) -> dict:
        return (
            next(
                (c for c in self.clients(include_revoked=True) if c["id"] == client_id),
                None,
            )
            or _missing()
        )

    def clients(self, *, include_revoked=False) -> list[dict]:
        with self._db() as (db, _):
            rows = db.execute(
                "SELECT id, name, loopback, login IS NOT NULL AS login_bound, "
                "secret IS NOT NULL AS enrolled, created_at, enrolled_at, "
                "last_used_at, revoked_at FROM clients ORDER BY created_at, id"
            ).fetchall()
            grants = db.execute(
                "SELECT client_id, server, class FROM grants"
            ).fetchall()
        by_client = {}
        for row in grants:
            by_client.setdefault(row["client_id"], {})[row["server"]] = row["class"]
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "loopback": bool(row["loopback"]),
                "enrolled": bool(row["enrolled"]),
                "login_bound": bool(row["login_bound"]),
                "grants": by_client.get(row["id"], {}),
                **{
                    key: _iso(row[key])
                    for key in (
                        "created_at",
                        "enrolled_at",
                        "last_used_at",
                        "revoked_at",
                    )
                },
            }
            for row in rows
            if include_revoked or row["revoked_at"] is None
        ]

    # catalog

    def save_catalog(self, server: str, tools: list[dict]) -> None:
        text = json.dumps(tools, separators=(",", ":"), sort_keys=True)
        with self._db(write=True) as (db, now):
            old = db.execute(
                "SELECT tools_json, version FROM catalog WHERE server = ?", (server,)
            ).fetchone()
            version = (old["version"] if old else 0) + (
                0 if old and old["tools_json"] == text else 1
            )
            db.execute(
                "INSERT INTO catalog (server, tools_json, version, built_at, checked_at, error) "
                "VALUES (?, ?, ?, ?, ?, NULL) ON CONFLICT(server) DO UPDATE SET "
                "tools_json = excluded.tools_json, version = excluded.version, "
                "built_at = excluded.built_at, checked_at = excluded.checked_at, error = NULL",
                (server, text, version, now, now),
            )

    def catalog_failed(self, server: str, code: str) -> None:
        """Record a failed rebuild; the last good tools stay."""
        with self._db(write=True) as (db, now):
            db.execute(
                "INSERT INTO catalog (server, tools_json, version, checked_at, error) "
                "VALUES (?, '[]', 0, ?, ?) ON CONFLICT(server) DO UPDATE SET "
                "checked_at = excluded.checked_at, error = excluded.error",
                (server, now, code),
            )

    def catalog(self) -> dict[str, dict]:
        with self._db() as (db, _):
            rows = db.execute(
                "SELECT server, tools_json, version, built_at, checked_at, error FROM catalog"
            ).fetchall()
        return {
            row["server"]: {
                "tools": json.loads(row["tools_json"]),
                "version": row["version"],
                "built_at": _iso(row["built_at"]),
                "checked_at": _iso(row["checked_at"]),
                "error": row["error"],
            }
            for row in rows
        }

    # audit

    def record_call(
        self, client_id, server, tool, kind, outcome, ms, size_in, size_out
    ):
        with self._db(write=True) as (db, now):
            db.execute(
                "INSERT INTO calls (at, client_id, server, tool, class, outcome, ms, "
                "bytes_in, bytes_out) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (now, client_id, server, tool, kind, outcome, ms, size_in, size_out),
            )

    def calls(self, limit: int = 100, client_id: str | None = None) -> list[dict]:
        with self._db() as (db, _):
            rows = db.execute(
                "SELECT id, at, client_id, server, tool, class, outcome, ms, bytes_in, "
                "bytes_out FROM calls WHERE ? IS NULL OR client_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (client_id, client_id, limit),
            ).fetchall()
        return [{**dict(row), "at": _iso(row["at"])} for row in rows]


def _missing():
    raise StoreError(404, "client_not_found")
