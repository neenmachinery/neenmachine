"""accounts.db: connections, sealed secrets, and the grants audit.

Every secret is sealed with AES-256-GCM (`nm_core.sealed`) under the master key in
the login Keychain. The additional data binds a row to its slot: a JSON array of
(provider, connection id, kind, key version), so a sealed value cannot be moved to
another connection or kind. Only metadata leaves this module, except `open_secret`,
which the broker calls for a granted token.
"""

from __future__ import annotations

import hashlib
import hmac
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
from nm_core.sealed import Sealed, SealedOpenError, open_sealed, seal

SERVICE = "accounts"
KEY_VERSION = 1
GRANT_RETENTION = timedelta(days=90)
WEBHOOK_SECRET = "webhook_secret"
PREVIOUS_WEBHOOK_SECRET = "webhook_secret_previous"
# After a rotation the old secret stays valid this long, so deliveries GitHub
# signed before the hooks were updated still verify.
PREVIOUS_SECRET_KEEP = timedelta(hours=24)

# hook_id is text: GitHub's numeric ids and Linear's UUIDs.
_HOOKS = """(
    connection_id TEXT NOT NULL REFERENCES connections (id) ON DELETE CASCADE,
    target TEXT NOT NULL,
    hook_id TEXT NOT NULL,
    secret_fingerprint TEXT NOT NULL,
    state TEXT NOT NULL,
    last_delivery_at TEXT,
    reconciled_at TEXT NOT NULL,
    PRIMARY KEY (connection_id, target)
)"""
_SCHEMA = f"""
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
CREATE TABLE IF NOT EXISTS oauth_states (
    state_hash TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    cookie_hash TEXT NOT NULL,
    nonce BLOB NOT NULL,
    ciphertext BLOB NOT NULL,
    key_version INTEGER NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hooks {_HOOKS};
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
        # Additive (S10): the last hook reconcile's summary; older code ignores it.
        columns = {row[1] for row in db.execute("PRAGMA table_info(connections)")}
        if "webhooks" not in columns:
            db.execute("ALTER TABLE connections ADD COLUMN webhooks TEXT")
        _hook_ids_as_text(db)


def _hook_ids_as_text(db: sqlite3.Connection) -> None:
    """S10 made `hooks.hook_id` INTEGER (GitHub ids); Linear's are UUID text. Copy
    the table once into one whose `hook_id` is TEXT, every row kept, in one
    transaction. Older code reads a GitHub id back as text and matches its hook by
    URL instead, so this is no rollback floor."""
    kinds = {row[1]: row[2] for row in db.execute("PRAGMA table_info(hooks)")}
    if kinds.get("hook_id") == "TEXT":
        return
    with transaction(db, write=True):
        db.execute(f"CREATE TABLE hooks_text {_HOOKS}")
        db.execute(
            "INSERT INTO hooks_text SELECT connection_id, target,"
            " CAST(hook_id AS TEXT), secret_fingerprint, state, last_delivery_at,"
            " reconciled_at FROM hooks"
        )
        db.execute("DROP TABLE hooks")
        db.execute("ALTER TABLE hooks_text RENAME TO hooks")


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
    account_id: str
    identity: dict
    status: str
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


def _open_row(key: bytes, provider: str, connection_id: str, kind: str, row) -> str:
    return open_sealed(
        key,
        Sealed(row["nonce"], row["ciphertext"]),
        _context(provider, connection_id, kind, row["key_version"]),
    ).decode()


def webhook_secret(key: bytes, connection: Connection) -> str:
    """The connection's current webhook secret; made (32 random bytes, hex) and
    sealed the first time it is asked for."""
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        row = db.execute(
            "SELECT nonce, ciphertext, key_version FROM secrets "
            "WHERE connection_id = ? AND kind = ?",
            (connection.id, WEBHOOK_SECRET),
        ).fetchone()
        if row is not None:
            return _open_row(
                key, connection.provider, connection.id, WEBHOOK_SECRET, row
            )
        value = secrets.token_hex(32)
        _put_secret(
            db, key, connection.provider, connection.id, WEBHOOK_SECRET, value, now()
        )
        return value


def rotate_webhook_secret(key: bytes, connection: Connection) -> None:
    """A new current secret; the old one becomes the previous for 24 h."""
    stamp = now()
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        row = db.execute(
            "SELECT nonce, ciphertext, key_version FROM secrets "
            "WHERE connection_id = ? AND kind = ?",
            (connection.id, WEBHOOK_SECRET),
        ).fetchone()
        if row is not None:
            old = _open_row(
                key, connection.provider, connection.id, WEBHOOK_SECRET, row
            )
            _put_secret(
                db,
                key,
                connection.provider,
                connection.id,
                PREVIOUS_WEBHOOK_SECRET,
                old,
                stamp,
            )
        _put_secret(
            db,
            key,
            connection.provider,
            connection.id,
            WEBHOOK_SECRET,
            secrets.token_hex(32),
            stamp,
        )


def webhook_secrets(key: bytes, provider: str) -> list[dict]:
    """Each connected connection's current webhook secret and, for 24 h after a
    rotation, its previous one: the broker's answer to activity, nothing else."""
    cutoff = (datetime.now(UTC) - PREVIOUS_SECRET_KEEP).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    with closing(connect(SERVICE)) as db:
        rows = db.execute(
            """
            SELECT c.id, s.kind, s.nonce, s.ciphertext, s.key_version, s.created_at
            FROM connections c JOIN secrets s ON s.connection_id = c.id
            WHERE c.provider = ? AND c.status = 'connected' AND s.kind IN (?, ?)
            ORDER BY c.id
            """,
            (provider, WEBHOOK_SECRET, PREVIOUS_WEBHOOK_SECRET),
        ).fetchall()
    found: dict[str, dict] = {}
    for row in rows:
        if row["kind"] == PREVIOUS_WEBHOOK_SECRET and row["created_at"] < cutoff:
            continue
        name = "current" if row["kind"] == WEBHOOK_SECRET else "previous"
        found.setdefault(row["id"], {"connection": row["id"]})[name] = _open_row(
            key, provider, row["id"], row["kind"], row
        )
    return [entry for entry in found.values() if "current" in entry]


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


def get_connection(connection_id: str) -> Connection | None:
    with closing(connect(SERVICE)) as db:
        row = db.execute(
            "SELECT * FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
    return None if row is None else _connection(row)


def connections_of(provider: str) -> list[Connection]:
    """Every connection of a provider, whatever its status."""
    with closing(connect(SERVICE)) as db:
        rows = db.execute(
            "SELECT * FROM connections WHERE provider = ? ORDER BY id", (provider,)
        ).fetchall()
    return [_connection(row) for row in rows]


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
            _open_row(key, row["provider"], connection_id, item["kind"], item),
            item["created_at"],
        )
        for item in rows
    }


def hooks(connection_id: str) -> list[dict]:
    with closing(connect(SERVICE)) as db:
        rows = db.execute(
            "SELECT target, hook_id, secret_fingerprint, state, last_delivery_at,"
            " reconciled_at FROM hooks WHERE connection_id = ? ORDER BY target",
            (connection_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def replace_hooks(connection_id: str, rows: list[dict]) -> None:
    """The connection's hook rows after a reconcile, all at once."""
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        if (
            db.execute(
                "SELECT 1 FROM connections WHERE id = ?", (connection_id,)
            ).fetchone()
            is None
        ):
            return  # disconnected while the reconcile ran
        db.execute("DELETE FROM hooks WHERE connection_id = ?", (connection_id,))
        db.executemany(
            """
            INSERT INTO hooks (connection_id, target, hook_id, secret_fingerprint,
                state, last_delivery_at, reconciled_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    connection_id,
                    row["target"],
                    row["hook_id"],
                    row["secret_fingerprint"],
                    row["state"],
                    row["last_delivery_at"],
                    row["reconciled_at"],
                )
                for row in rows
            ],
        )


def set_webhooks(connection_id: str, summary: dict) -> None:
    """The reconcile's summary (metadata only) for the page and for activity."""
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        db.execute(
            "UPDATE connections SET webhooks = ? WHERE id = ?",
            (json.dumps(summary, separators=(",", ":")), connection_id),
        )


def _webhooks(connection_id: str, summary: str | None, hook_rows: list) -> dict | None:
    if summary is None:
        return None
    rows = [row for row in hook_rows if row["connection_id"] == connection_id]
    deliveries = [row["last_delivery_at"] for row in rows if row["last_delivery_at"]]
    return json.loads(summary) | {
        "ok": sum(row["state"] == "ok" for row in rows),
        "failing": sum(row["state"] != "ok" for row in rows),
        "last_delivery_at": max(deliveries, default=None),
    }


def _connection(row: sqlite3.Row) -> Connection:
    return Connection(
        row["id"],
        row["provider"],
        row["account"],
        row["account_id"],
        json.loads(row["identity"]),
        row["status"],
        tuple(json.loads(row["scopes"])),
        row["expires_at"],
    )


class OAuthStateRefused(Exception):
    """A callback state that is unknown, used, foreign, or bound to another
    cookie (`code` "state"), or expired (`code` "expired")."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _state_context(provider: str, state_hash: str) -> str:
    return json.dumps(
        [provider, "oauth_state", state_hash, KEY_VERSION], separators=(",", ":")
    )


def put_oauth_state(
    key: bytes, provider: str, value: str, ttl: timedelta
) -> tuple[str, str]:
    """A new one-use OAuth state that carries `value` sealed, and the cookie value
    that binds it to the browser that started it: (state, cookie)."""
    state, cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    state_hash = _hash(state)
    sealed = seal(key, value.encode(), _state_context(provider, state_hash))
    moment = datetime.now(UTC)
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        db.execute("DELETE FROM oauth_states WHERE expires_at < ?", (_stamp(moment),))
        db.execute(
            """
            INSERT INTO oauth_states (state_hash, provider, cookie_hash, nonce,
                ciphertext, key_version, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                state_hash,
                provider,
                _hash(cookie),
                sealed.nonce,
                sealed.ciphertext,
                KEY_VERSION,
                _stamp(moment + ttl),
            ),
        )
    return state, cookie


def take_oauth_state(
    key: bytes, provider: str, state: str | None, cookie: str | None
) -> str:
    """The value of a state; the state is used up by this call, matched or not."""
    if not state or not cookie or len(state) > 256 or len(cookie) > 256:
        raise OAuthStateRefused("state")
    state_hash = _hash(state)
    with closing(connect(SERVICE)) as db, transaction(db, write=True):
        row = db.execute(
            "SELECT * FROM oauth_states WHERE state_hash = ? AND provider = ?",
            (state_hash, provider),
        ).fetchone()
        db.execute("DELETE FROM oauth_states WHERE state_hash = ?", (state_hash,))
    if row is None or not hmac.compare_digest(row["cookie_hash"], _hash(cookie)):
        raise OAuthStateRefused("state")
    if datetime.fromisoformat(row["expires_at"]) <= datetime.now(UTC):
        raise OAuthStateRefused("expired")
    try:
        return open_sealed(
            key,
            Sealed(row["nonce"], row["ciphertext"]),
            _state_context(provider, state_hash),
        ).decode()
    except SealedOpenError:
        raise OAuthStateRefused("state") from None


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
        hook_rows = db.execute(
            "SELECT connection_id, state, last_delivery_at FROM hooks"
        ).fetchall()
    used: dict[str, list[dict]] = {}
    for row in clients:
        used.setdefault(row["connection_id"], []).append(
            {"client": row["client"], "last_used_at": row["at"]}
        )
    return [
        _metadata(row)
        | {
            "clients": used.get(row["id"], []),
            "webhooks": _webhooks(row["id"], row["webhooks"], hook_rows),
        }
        for row in rows
    ]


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
    return _connection(rows[0])


def open_secret(key: bytes, connection: Connection, kind: str) -> str:
    with closing(connect(SERVICE)) as db:
        row = db.execute(
            "SELECT nonce, ciphertext, key_version FROM secrets "
            "WHERE connection_id = ? AND kind = ?",
            (connection.id, kind),
        ).fetchone()
    if row is None:
        raise NotConnected
    return _open_row(key, connection.provider, connection.id, kind, row)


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
