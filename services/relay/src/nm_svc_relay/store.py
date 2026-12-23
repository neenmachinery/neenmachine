"""Durable presence, delivery cursors and paired message retention."""

import json
import secrets
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from time import time
from uuid import uuid4

from nm_core.db import connect, transaction

TTL = 86400
LEASE = 90
CAP = 100_000
PRUNE_BATCH = 1000
AUTHORITY_ENVELOPE = "relay_authority_envelope_v1"
CAPABILITIES = frozenset({AUTHORITY_ENVELOPE})

SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    id TEXT PRIMARY KEY, slug TEXT NOT NULL, secret BLOB NOT NULL UNIQUE,
    created_at REAL NOT NULL, revoked_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS live_machine_slug ON machines(slug) WHERE revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS enrollment_tokens (
    id TEXT PRIMARY KEY, secret BLOB NOT NULL UNIQUE,
    created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS recipient_cursors (
    key INTEGER PRIMARY KEY,
    machine_id TEXT NOT NULL REFERENCES machines(id), project_id TEXT NOT NULL,
    session_id TEXT NOT NULL, name TEXT NOT NULL,
    acked_cursor INTEGER NOT NULL, updated_at REAL NOT NULL,
    UNIQUE (machine_id, project_id, session_id, name)
);
CREATE TABLE IF NOT EXISTS joins (
    id TEXT PRIMARY KEY, secret BLOB NOT NULL UNIQUE,
    recipient INTEGER NOT NULL UNIQUE REFERENCES recipient_cursors(key),
    address TEXT NOT NULL, lease_expires_at REAL NOT NULL,
    highest_issued_cursor INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS joins_address ON joins(address, lease_expires_at);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, sender INTEGER NOT NULL REFERENCES recipient_cursors(key),
    "from" TEXT NOT NULL, from_session_id TEXT NOT NULL,
    "to" TEXT NOT NULL, to_session_id TEXT NOT NULL,
    kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, in_reply_to TEXT,
    created_at REAL NOT NULL, expires_at REAL NOT NULL, acknowledged_at REAL
);
CREATE TABLE IF NOT EXISTS replay (
    cursor INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient INTEGER NOT NULL REFERENCES recipient_cursors(key),
    message_id TEXT UNIQUE NOT NULL REFERENCES messages(id) ON DELETE RESTRICT,
    created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS replay_recipient ON replay(recipient, cursor);
CREATE INDEX IF NOT EXISTS replay_expiry ON replay(expires_at, cursor);
CREATE TABLE IF NOT EXISTS send_receipts (
    sender INTEGER NOT NULL REFERENCES recipient_cursors(key),
    key TEXT NOT NULL,
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (sender, key)
);
CREATE INDEX IF NOT EXISTS send_receipts_message ON send_receipts(message_id);
CREATE VIEW IF NOT EXISTS presence AS
    SELECT j.rowid AS position, j.id, j.secret, j.address, j.lease_expires_at,
        j.highest_issued_cursor, j.recipient, c.machine_id, c.session_id,
        c.acked_cursor, m.revoked_at
    FROM joins j JOIN recipient_cursors c ON c.key = j.recipient
    JOIN machines m ON m.id = c.machine_id;
"""
ACTIVE = "revoked_at IS NULL AND lease_expires_at > ?"
MESSAGE_FIELDS = (
    'id, "from", from_session_id, "to", to_session_id, kind, title, body, '
    "in_reply_to, created_at, expires_at"
)


class RelayError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def digest(secret):
    return sha256(secret.encode("utf-8")).digest()


def record(row, **extra):
    return {
        key: datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")
        if value is not None and key.endswith("_at")
        else value
        for key, value in {**dict(row), **extra}.items()
    }


class Store:
    def __init__(self, clock=time):
        self.clock = clock

    @contextmanager
    def _transaction(self, *, write=False, prune=False):
        with closing(connect("relay")) as db:
            if prune:
                with transaction(db, write=True):
                    self._prune(db, self.clock())
            with transaction(db, write=write):
                yield db, self.clock()

    def initialize(self):
        with closing(connect("relay")) as db:
            db.executescript(SCHEMA)
            with transaction(db, write=True):
                for table, column, definition in (
                    ("messages", "authority_envelope", "BLOB NULL"),
                    ("joins", "authority_envelope_v1", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if column not in {
                        row["name"] for row in db.execute(f"PRAGMA table_info({table})")
                    }:
                        db.execute(
                            f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                        )
        with self._transaction(prune=True):
            pass

    @staticmethod
    def _prune(db, now):
        pairs = db.execute(
            "SELECT message_id FROM replay WHERE expires_at <= ? "
            "ORDER BY expires_at, cursor LIMIT ?",
            (now, PRUNE_BATCH),
        ).fetchall()
        db.executemany("DELETE FROM replay WHERE message_id = ?", pairs)
        db.executemany("DELETE FROM messages WHERE id = ?", pairs)
        db.execute("DELETE FROM enrollment_tokens WHERE expires_at <= ?", (now,))

    def create_token(self):
        token = secrets.token_urlsafe(32)
        with self._transaction(write=True, prune=True) as (db, now):
            row = db.execute(
                "INSERT INTO enrollment_tokens (id, secret, created_at, expires_at) VALUES (?, ?, ?, ?) "
                "RETURNING id, created_at, expires_at",
                (uuid4().hex, digest(token), now, now + 300),
            ).fetchone()
        return record(row, token=token)

    def revoke_token(self, id):
        with self._transaction(write=True, prune=True) as (db, _):
            db.execute("DELETE FROM enrollment_tokens WHERE id = ?", (id,))

    def enroll(self, slug, token_hash):
        bearer = secrets.token_urlsafe(32)
        machine_id = uuid4().hex
        with self._transaction(write=True, prune=True) as (db, now):
            consumed = db.execute(
                "DELETE FROM enrollment_tokens WHERE secret = ? AND expires_at > ?",
                (token_hash, now),
            )
            if not consumed.rowcount:
                raise RelayError(401, "unauthorized")
            if db.execute(
                "SELECT 1 FROM machines WHERE slug = ? AND revoked_at IS NULL", (slug,)
            ).fetchone():
                raise RelayError(409, "machine_slug_in_use")
            db.execute(
                "INSERT INTO machines (id, slug, secret, created_at) VALUES (?, ?, ?, ?)",
                (machine_id, slug, digest(bearer), now),
            )
        return {"machine_id": machine_id, "slug": slug, "bearer": bearer}

    def revoke_machine(self, id):
        with self._transaction(write=True, prune=True) as (db, now):
            changed = db.execute(
                "UPDATE machines SET revoked_at = coalesce(revoked_at, ?) WHERE id = ?",
                (now, id),
            )
            if not changed.rowcount:
                raise RelayError(404, "machine_not_found")
            joins = db.execute(
                "SELECT recipient, id FROM presence WHERE machine_id = ?", (id,)
            ).fetchall()
        return {"ok": True}, joins

    def join(self, machine_hash, project_id, session_id, name, capabilities=()):
        accepted = sorted(CAPABILITIES.intersection(capabilities))
        bearer = secrets.token_urlsafe(32)
        with self._transaction(write=True, prune=True) as (db, now):
            machine = db.execute(
                "SELECT id, slug FROM machines WHERE secret = ? AND revoked_at IS NULL",
                (machine_hash,),
            ).fetchone()
            if machine is None:
                raise RelayError(401, "unauthorized")
            address = f"{machine['slug']}/{project_id}/{name}"
            active = db.execute(
                f"SELECT machine_id, session_id FROM presence WHERE address = ? AND {ACTIVE}",
                (address, now),
            ).fetchone()
            if active is not None:
                if (active["machine_id"], active["session_id"]) != (
                    machine["id"],
                    session_id,
                ):
                    raise RelayError(409, "address_in_use")
            elif (
                db.execute(
                    f"SELECT count(*) FROM presence WHERE machine_id = ? AND {ACTIVE}",
                    (machine["id"], now),
                ).fetchone()[0]
                >= 20
            ):
                raise RelayError(409, "join_limit")
            key = (machine["id"], project_id, session_id, name)
            db.execute(
                "INSERT INTO recipient_cursors (machine_id, project_id, session_id, name, acked_cursor, updated_at) "
                "VALUES (?, ?, ?, ?, (SELECT coalesce(max(cursor), 0) FROM replay), ?) ON CONFLICT DO NOTHING",
                (*key, now),
            )
            cursor = db.execute(
                "SELECT key, acked_cursor FROM recipient_cursors WHERE machine_id = ? AND project_id = ? "
                "AND session_id = ? AND name = ?",
                key,
            ).fetchone()
            replaced = db.execute(
                "DELETE FROM joins WHERE recipient = ? RETURNING id", (cursor["key"],)
            ).fetchone()
            join_id = uuid4().hex
            db.execute(
                "INSERT INTO joins (id, secret, recipient, address, lease_expires_at, highest_issued_cursor, "
                "authority_envelope_v1) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    join_id,
                    digest(bearer),
                    cursor["key"],
                    address,
                    now + LEASE,
                    cursor["acked_cursor"],
                    AUTHORITY_ENVELOPE in accepted,
                ),
            )
        joined = record(
            {"join_id": join_id, "address": address, "lease_expires_at": now + LEASE},
            bearer=bearer,
            capabilities=accepted,
        )
        return joined, [(cursor["key"], replaced["id"])] if replaced else []

    @staticmethod
    def _join(db, now, secret):
        row = db.execute(
            "SELECT p.*, j.authority_envelope_v1 FROM presence p JOIN joins j USING (id) "
            "WHERE p.secret = ? AND p.revoked_at IS NULL AND p.lease_expires_at > ?",
            (secret, now),
        ).fetchone()
        if row is None:
            raise RelayError(401, "unauthorized")
        return row

    def stream_join(self, secret):
        with self._transaction() as (db, now):
            join = self._join(db, now, secret)
            return join["id"], join["recipient"]

    def renew(self, secret):
        _, expiry = self._set_lease(secret, leave=False)
        return record({"lease_expires_at": expiry})

    def leave(self, secret):
        join, _ = self._set_lease(secret, leave=True)
        return {"ok": True}, [(join["recipient"], join["id"])]

    def _set_lease(self, secret, *, leave):
        with self._transaction(write=True, prune=True) as (db, now):
            join = self._join(db, now, secret)
            expiry = now if leave else now + LEASE
            db.execute(
                "UPDATE joins SET lease_expires_at = ? WHERE id = ?",
                (expiry, join["id"]),
            )
        return join, expiry

    @staticmethod
    def _delete_expired(db, message_id, now):
        db.execute(
            "DELETE FROM replay WHERE message_id = ? AND expires_at <= ?",
            (message_id, now),
        )
        db.execute(
            "DELETE FROM messages WHERE id = ? AND expires_at <= ?",
            (message_id, now),
        )

    @staticmethod
    def _check_capacity(db, added):
        if (
            db.execute(
                "SELECT (SELECT count(*) FROM messages) + (SELECT count(*) FROM replay) "
                "+ (SELECT count(*) FROM send_receipts)"
            ).fetchone()[0]
            + added
            > CAP
        ):
            raise RelayError(503, "capacity")

    def send(
        self,
        secret,
        *,
        id,
        to,
        kind,
        title,
        body,
        in_reply_to,
        authority_envelope=None,
        idempotency_key=None,
    ):
        content = (to, kind, title, body, in_reply_to, authority_envelope)
        request_fields = (id, *content)
        with self._transaction(write=True) as (db, now):
            sender = self._join(db, now, secret)
            expired_receipt_id = None
            if idempotency_key is not None:
                receipt = db.execute(
                    'SELECT r.status, r.response_json, m.id, m."to", m.kind, m.title, '
                    "m.body, m.in_reply_to, m.authority_envelope, m.expires_at "
                    "FROM send_receipts r JOIN messages m ON m.id = r.message_id "
                    "WHERE r.sender = ? AND r.key = ?",
                    (sender["recipient"], idempotency_key),
                ).fetchone()
                if receipt is not None:
                    if receipt["expires_at"] > now:
                        stored_fields = (
                            receipt["id"],
                            receipt["to"],
                            receipt["kind"],
                            receipt["title"],
                            receipt["body"],
                            receipt["in_reply_to"],
                            receipt["authority_envelope"],
                        )
                        if stored_fields != request_fields:
                            raise RelayError(409, "idempotency_conflict")
                        return (
                            None,
                            receipt["status"],
                            json.loads(receipt["response_json"]),
                        )
                    expired_receipt_id = receipt["id"]
            existing = db.execute(
                'SELECT sender, "to", kind, title, body, in_reply_to, authority_envelope, expires_at '
                "FROM messages WHERE id = ? AND expires_at > ?",
                (id, now),
            ).fetchone()
            if existing is not None:
                if tuple(existing)[:-1] != (sender["recipient"], *content):
                    raise RelayError(409, "id_conflict")
                result = record({"id": id, "expires_at": existing["expires_at"]})
                if idempotency_key is not None:
                    self._prune(db, now)
                    if expired_receipt_id is not None:
                        self._delete_expired(db, expired_receipt_id, now)
                    self._check_capacity(db, 1)
                    db.execute(
                        "INSERT INTO send_receipts (sender, key, message_id, status, response_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            sender["recipient"],
                            idempotency_key,
                            id,
                            200,
                            json.dumps(result, separators=(",", ":")),
                            now,
                        ),
                    )
                return None, 200, result
            # Retries above use stored identity; only new sends need live negotiation.
            target = db.execute(
                "SELECT p.recipient, p.session_id, j.authority_envelope_v1 "
                "FROM presence p JOIN joins j USING (id) "
                "WHERE p.address = ? AND p.revoked_at IS NULL AND p.lease_expires_at > ?",
                (to, now),
            ).fetchone()
            if authority_envelope is not None and (
                not sender["authority_envelope_v1"]
                or target is None
                or not target["authority_envelope_v1"]
            ):
                raise RelayError(409, "capability_unavailable")
            if target is None:
                raise RelayError(409, "recipient_not_joined")
            self._prune(db, now)
            self._delete_expired(db, id, now)
            if expired_receipt_id is not None and expired_receipt_id != id:
                self._delete_expired(db, expired_receipt_id, now)
            self._check_capacity(db, 3 if idempotency_key is not None else 2)
            expiry = now + TTL
            result = record({"id": id, "expires_at": expiry})
            db.execute(
                f"INSERT INTO messages (sender, {MESSAGE_FIELDS}, authority_envelope) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sender["recipient"],
                    id,
                    sender["address"],
                    sender["session_id"],
                    to,
                    target["session_id"],
                    kind,
                    title,
                    body,
                    in_reply_to,
                    now,
                    expiry,
                    authority_envelope,
                ),
            )
            db.execute(
                "INSERT INTO replay (recipient, message_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (target["recipient"], id, now, expiry),
            )
            if idempotency_key is not None:
                db.execute(
                    "INSERT INTO send_receipts (sender, key, message_id, status, response_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        sender["recipient"],
                        idempotency_key,
                        id,
                        201,
                        json.dumps(result, separators=(",", ":")),
                        now,
                    ),
                )
        return target["recipient"], 201, result

    def ack(self, secret, cursor):
        with self._transaction(write=True, prune=True) as (db, now):
            join = self._join(db, now, secret)
            if cursor > join["highest_issued_cursor"]:
                raise RelayError(409, "cursor_not_issued")
            previous = join["acked_cursor"]
            if cursor > previous:
                db.execute(
                    "UPDATE messages SET acknowledged_at = ? WHERE expires_at > ? AND id IN "
                    "(SELECT message_id FROM replay WHERE recipient = ? AND cursor > ? AND cursor <= ?)",
                    (now, now, join["recipient"], previous, cursor),
                )
                db.execute(
                    "UPDATE recipient_cursors SET acked_cursor = ?, updated_at = ? WHERE key = ?",
                    (cursor, now, join["recipient"]),
                )
        return {"acked_cursor": max(previous, cursor)}

    def next_event(self, secret, after):
        with self._transaction() as (db, now):
            join = self._join(db, now, secret)
            row = db.execute(
                f"SELECT r.cursor, {MESSAGE_FIELDS}, "
                "CASE WHEN ? THEN authority_envelope END AS authority_envelope FROM messages JOIN "
                "(SELECT cursor, message_id FROM replay WHERE recipient = ? AND cursor > ? AND expires_at > ? "
                "ORDER BY cursor LIMIT 1) r ON id = r.message_id WHERE expires_at > ?",
                (
                    join["authority_envelope_v1"],
                    join["recipient"],
                    max(after, join["acked_cursor"]),
                    now,
                    now,
                ),
            ).fetchone()
        if row is None:
            return None
        cursor = row["cursor"]
        with self._transaction(write=True) as (db, now):
            join = self._join(db, now, secret)
            if cursor <= join["acked_cursor"]:
                return cursor, 0, join["lease_expires_at"], None
            if row["expires_at"] > now:
                db.execute(
                    "UPDATE joins SET highest_issued_cursor = max(highest_issued_cursor, ?) WHERE id = ?",
                    (cursor, join["id"]),
                )
        fields = dict(row)
        fields.pop("cursor")
        if fields["authority_envelope"] is None:
            del fields["authority_envelope"]
        return cursor, row["expires_at"], join["lease_expires_at"], record(fields)

    def list_addresses(self, secret, limit, cursor):
        with self._transaction() as (db, now):
            self._join(db, now, secret)
            rows = db.execute(
                f"SELECT address AS position, address FROM presence WHERE {ACTIVE} AND address > ? "
                "ORDER BY address LIMIT ?",
                (now, cursor, limit + 1),
            ).fetchall()
        return self._page(rows, limit)

    def list_admin(self, collection, limit, cursor):
        with self._transaction() as (db, now):
            position = "position" if collection == "joins" else "rowid"
            query, args = {
                "machines": (
                    "SELECT rowid AS position, id, slug, created_at, revoked_at FROM machines WHERE 1",
                    (),
                ),
                "tokens": (
                    "SELECT rowid AS position, id, created_at, expires_at FROM enrollment_tokens WHERE expires_at > ?",
                    (now,),
                ),
                "joins": (
                    (
                        f"SELECT position, id, machine_id, address, session_id, lease_expires_at, "
                        f"CASE WHEN {ACTIVE} THEN 'active' ELSE 'stale' END AS state FROM presence WHERE 1"
                    ),
                    (now,),
                ),
                "messages": (
                    (
                        f"SELECT rowid AS position, {MESSAGE_FIELDS}, acknowledged_at, "
                        "CASE WHEN acknowledged_at IS NULL THEN 'pending import' ELSE 'acknowledged' END AS delivery_state "
                        "FROM messages WHERE expires_at > ?"
                    ),
                    (now,),
                ),
            }[collection]
            rows = db.execute(
                f"{query} AND (? IS NULL OR {position} < ?) ORDER BY {position} DESC LIMIT ?",
                (*args, cursor, cursor, limit + 1),
            ).fetchall()
        return self._page(rows, limit)

    @staticmethod
    def _page(rows, limit):
        items = []
        for row in rows[:limit]:
            fields = dict(row)
            fields.pop("position")
            items.append(record(fields))
        return {
            "items": items,
            "next_cursor": str(rows[limit - 1]["position"])
            if len(rows) > limit
            else None,
        }
