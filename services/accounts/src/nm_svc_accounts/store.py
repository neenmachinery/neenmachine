"""accounts.db: connections, sealed secrets, and the grants audit.

Every secret is sealed with AES-256-GCM (`nm_core.sealed`) under the master key in
the login Keychain. The additional data binds a row to its slot: a JSON array of
(provider, connection id, kind, key version), so a sealed value cannot be moved to
another connection or kind. Only metadata leaves this module, except `open_secret`,
which the broker calls for a granted token.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nm_core.config import data_dir
from nm_core.db import connect, transaction
from nm_core.sealed import Sealed, open_sealed, seal

SERVICE = "accounts"
KEY_VERSION = 1
GRANT_RETENTION = timedelta(days=90)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    account_id TEXT NOT NULL,
    identity TEXT NOT NULL,
    scopes TEXT NOT NULL,
    status TEXT NOT NULL,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_used_at TEXT,
    UNIQUE (provider, account_id)
);
CREATE TABLE IF NOT EXISTS secrets (
    connection_id TEXT NOT NULL REFERENCES connections (id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    nonce BLOB NOT NULL,
    ciphertext BLOB NOT NULL,
    key_version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (connection_id, kind)
);
CREATE TABLE IF NOT EXISTS grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    client TEXT NOT NULL,
    provider TEXT NOT NULL,
    account TEXT,
    connection_id TEXT,
    purpose TEXT NOT NULL,
    outcome TEXT NOT NULL,
    peer_pid INTEGER,
    executable TEXT,
    fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS grants_at ON grants (at);
CREATE INDEX IF NOT EXISTS grants_connection ON grants (connection_id, client, at);
"""


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def directory() -> Path:
    return data_dir() / SERVICE


def initialize() -> None:
    """Create the owner-only directory and database, then the schema."""
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    database = root / f"{SERVICE}.db"
    os.close(os.open(database, os.O_CREAT | os.O_WRONLY, 0o600))
    os.chmod(database, 0o600)
    with closing(connect(SERVICE)) as db:
        db.executescript(_SCHEMA)


def _context(provider: str, connection_id: str, kind: str, version: int) -> str:
    return json.dumps([provider, connection_id, kind, version], separators=(",", ":"))


def fingerprint(token: str) -> str:
    """First 8 hex of SHA-256: enough to match an audit row, useless as a token."""
    return hashlib.sha256(token.encode()).hexdigest()[:8]


@dataclass(frozen=True, slots=True)
class Connection:
    id: str
    provider: str
    account: str
    scopes: tuple[str, ...]
    expires_at: str | None


def _metadata(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "provider": row["provider"],
        "account": row["account"],
        "account_id": row["account_id"],
        "identity": json.loads(row["identity"]),
        "status": row["status"],
        "scopes": json.loads(row["scopes"]),
        "expires_at": row["expires_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_used_at": row["last_used_at"],
    }


def save_connection(
    key: bytes,
    *,
    provider: str,
    account: str,
    account_id: str,
    identity: dict,
    scopes: list[str],
    secrets_by_kind: dict[str, str],
    expires_at: str | None = None,
    status: str = "connected",
) -> dict:
    """Insert or replace the connection for (provider, account id) and seal its
    secrets (kind -> value); `expires_at` is the access credential's expiry."""
    stamp = now()
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        row = db.execute(
            "SELECT id FROM connections WHERE provider = ? AND account_id = ?",
            (provider, account_id),
        ).fetchone()
        connection_id = row["id"] if row else f"con_{secrets.token_hex(8)}"
        db.execute(
            """
            INSERT INTO connections (id, provider, account, account_id, identity, scopes,
                status, expires_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET account = excluded.account,
                identity = excluded.identity, scopes = excluded.scopes,
                status = excluded.status, expires_at = excluded.expires_at,
                updated_at = excluded.updated_at
            """,
            (
                connection_id,
                provider,
                account,
                account_id,
                json.dumps(identity),
                json.dumps(scopes),
                status,
                expires_at,
                stamp,
                stamp,
            ),
        )
        for kind, value in secrets_by_kind.items():
            _put_secret(db, key, provider, connection_id, kind, value, stamp)
        return _metadata(
            db.execute(
                "SELECT * FROM connections WHERE id = ?", (connection_id,)
            ).fetchone()
        )


def _put_secret(
    db: sqlite3.Connection,
    key: bytes,
    provider: str,
    connection_id: str,
    kind: str,
    value: str,
    stamp: str,
) -> None:
    sealed = seal(
        key, value.encode(), _context(provider, connection_id, kind, KEY_VERSION)
    )
    db.execute(
        """
        INSERT INTO secrets (connection_id, kind, nonce, ciphertext, key_version, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (connection_id, kind) DO UPDATE SET nonce = excluded.nonce,
            ciphertext = excluded.ciphertext, key_version = excluded.key_version,
            created_at = excluded.created_at
        """,
        (connection_id, kind, sealed.nonce, sealed.ciphertext, KEY_VERSION, stamp),
    )


_UNSET = object()


def update_connection(
    key: bytes | None,
    connection_id: str,
    *,
    account: str | None = None,
    identity: dict | None = None,
    scopes: list[str] | None = None,
    status: str | None = None,
    expires_at=_UNSET,
    secrets_by_kind: dict[str, str] | None = None,
    drop_kinds: tuple[str, ...] = (),
) -> dict | None:
    """Change some fields and secrets of one connection in one transaction; None
    when it is gone (disconnected meanwhile). `identity` is merged into the stored one."""
    stamp = now()
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        row = db.execute(
            "SELECT * FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
        if row is None:
            return None
        merged = json.loads(row["identity"]) | (identity or {})
        db.execute(
            """
            UPDATE connections SET account = ?, identity = ?, scopes = ?, status = ?,
                expires_at = ?, updated_at = ? WHERE id = ?
            """,
            (
                account if account is not None else row["account"],
                json.dumps(merged),
                json.dumps(scopes) if scopes is not None else row["scopes"],
                status if status is not None else row["status"],
                row["expires_at"] if expires_at is _UNSET else expires_at,
                stamp,
                connection_id,
            ),
        )
        if secrets_by_kind:
            if key is None:
                raise ValueError("sealing needs the key")
            for kind, value in secrets_by_kind.items():
                _put_secret(db, key, row["provider"], connection_id, kind, value, stamp)
        for kind in drop_kinds:
            db.execute(
                "DELETE FROM secrets WHERE connection_id = ? AND kind = ?",
                (connection_id, kind),
            )
        return _metadata(
            db.execute(
                "SELECT * FROM connections WHERE id = ?", (connection_id,)
            ).fetchone()
        )


def find_connection(connection_id: str) -> dict | None:
    """One connection's metadata, or None."""
    with closing(connect(SERVICE)) as db:
        row = db.execute(
            "SELECT * FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
    return None if row is None else _metadata(row)


def provider_connections(provider: str) -> list[dict]:
    """Metadata of every connection of a provider, whatever its status."""
    with closing(connect(SERVICE)) as db:
        rows = db.execute(
            "SELECT * FROM connections WHERE provider = ? ORDER BY id", (provider,)
        ).fetchall()
    return [_metadata(row) for row in rows]


def read_secrets(key: bytes, connection_id: str) -> dict[str, tuple[str, str]]:
    """Every secret of one connection: kind -> (value, sealed at). Callers keep
    the values in memory only."""
    with closing(connect(SERVICE)) as db:
        row = db.execute(
            "SELECT provider FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
        if row is None:
            return {}
        rows = db.execute(
            "SELECT kind, nonce, ciphertext, key_version, created_at FROM secrets"
            " WHERE connection_id = ?",
            (connection_id,),
        ).fetchall()
    return {
        item["kind"]: (
            open_sealed(
                key,
                Sealed(item["nonce"], item["ciphertext"]),
                _context(
                    row["provider"], connection_id, item["kind"], item["key_version"]
                ),
            ).decode(),
            item["created_at"],
        )
        for item in rows
    }


def list_connections() -> list[dict]:
    with closing(connect(SERVICE)) as db:
        rows = db.execute(
            "SELECT * FROM connections ORDER BY provider, account, id"
        ).fetchall()
        clients = db.execute(
            """
            SELECT connection_id, client, max(at) AS at FROM grants
            WHERE outcome = 'granted' AND connection_id IS NOT NULL
            GROUP BY connection_id, client ORDER BY client
            """
        ).fetchall()
    used: dict[str, list[dict]] = {}
    for row in clients:
        used.setdefault(row["connection_id"], []).append(
            {"client": row["client"], "last_used_at": row["at"]}
        )
    return [_metadata(row) | {"clients": used.get(row["id"], [])} for row in rows]


class Ambiguous(Exception):
    pass


class NotConnected(Exception):
    pass


def select_connection(provider: str, account: str | None) -> Connection:
    """The one connected connection for `provider`, by account label or id when named."""
    with closing(connect(SERVICE)) as db:
        rows = db.execute(
            "SELECT * FROM connections WHERE provider = ? AND status = 'connected'",
            (provider,),
        ).fetchall()
    if account is not None:
        rows = [row for row in rows if account in (row["account"], row["id"])]
    if not rows:
        raise NotConnected
    if len(rows) > 1:
        raise Ambiguous
    row = rows[0]
    return Connection(
        row["id"],
        row["provider"],
        row["account"],
        tuple(json.loads(row["scopes"])),
        row["expires_at"],
    )


def open_secret(key: bytes, connection: Connection, kind: str) -> str:
    with closing(connect(SERVICE)) as db:
        row = db.execute(
            "SELECT nonce, ciphertext, key_version FROM secrets "
            "WHERE connection_id = ? AND kind = ?",
            (connection.id, kind),
        ).fetchone()
    if row is None:
        raise NotConnected
    return open_sealed(
        key,
        Sealed(row["nonce"], row["ciphertext"]),
        _context(connection.provider, connection.id, kind, row["key_version"]),
    ).decode()


def delete_connection(connection_id: str) -> bool:
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        return (
            db.execute(
                "DELETE FROM connections WHERE id = ?", (connection_id,)
            ).rowcount
            > 0
        )


def record_grant(
    *,
    client: str,
    provider: str,
    purpose: str,
    outcome: str,
    account: str | None = None,
    connection_id: str | None = None,
    peer_pid: int | None = None,
    executable: str | None = None,
    token: str | None = None,
) -> None:
    """One audit row per grant or refusal; the token only as its fingerprint."""
    stamp = now()
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        db.execute(
            """
            INSERT INTO grants (at, client, provider, account, connection_id, purpose,
                outcome, peer_pid, executable, fingerprint)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                stamp,
                client,
                provider,
                account,
                connection_id,
                purpose,
                outcome,
                peer_pid,
                executable,
                fingerprint(token) if token is not None else None,
            ),
        )
        if outcome == "granted" and connection_id is not None:
            db.execute(
                "UPDATE connections SET last_used_at = ? WHERE id = ?",
                (stamp, connection_id),
            )


def prune_grants() -> None:
    """Daily: drop audit rows older than 90 days."""
    cutoff = (datetime.now(UTC) - GRANT_RETENTION).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        db.execute("DELETE FROM grants WHERE at < ?", (cutoff,))
