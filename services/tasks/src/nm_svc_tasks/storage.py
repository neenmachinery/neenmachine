"""SQLite ownership of tasks, including all write preconditions, outbox events, and cache changes."""

import logging
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from time import sleep
from uuid import uuid4

from nm_core.db import DatabaseBusy, connect, transaction
from nm_core.detail_limits import DetailBudget, DetailTooLarge
from pydantic import ValidationError

from .model import (
    ARC_STATUSES,
    BUILT_IN_VIEWS,
    MAX_INTEGER,
    PRIORITIES,
    STATUSES,
    ArcCreate,
    ArcPatch,
    Author,
    BulkTicketChanges,
    DocCreate,
    DocPatch,
    ProjectCreate,
    ProjectPatch,
    TaskError,
    TicketBulkEdit,
    TicketCreate,
    TicketPatch,
    ViewCreate,
    ViewFilter,
    ViewPatch,
    ticket_cursor,
    view_name_key,
)


def _rank(column, choices):
    return (
        f"CASE {column} "
        + " ".join(
            f"WHEN '{choice}' THEN {rank}" for rank, choice in enumerate(choices)
        )
        + " END"
    )


# Queue order: status groups in STATUSES order, most urgent first, then newest. Both ranks
# count down so every key sorts descending and one row-value comparison is the cursor.
def _queue_keys(table=""):
    return (
        _rank(f"{table}status", reversed(STATUSES)),
        _rank(f"{table}priority", PRIORITIES),
    )


_QUEUE_INDEX = ", ".join((*_queue_keys(), "created_at", "id"))


_AUDIT = """
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_login TEXT,
    updated_by TEXT NOT NULL,
    updated_login TEXT
"""
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    next_ticket_number INTEGER NOT NULL DEFAULT 1 CHECK (next_ticket_number > 0),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    archived_at TEXT,
    deleted_at TEXT,
    {_AUDIT}
);
CREATE TABLE IF NOT EXISTS arcs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN {ARC_STATUSES}),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    {_AUDIT}
);
CREATE INDEX IF NOT EXISTS arcs_project_status ON arcs(project_id, status, updated_at DESC, id);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    arc_id TEXT REFERENCES arcs(id) ON DELETE SET NULL,
    number INTEGER NOT NULL CHECK (number > 0),
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'backlog' CHECK (status IN {STATUSES}),
    priority TEXT NOT NULL DEFAULT 'none' CHECK (priority IN {PRIORITIES}),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    {_AUDIT},
    UNIQUE(project_id, number)
);
CREATE INDEX IF NOT EXISTS tickets_project_status ON tickets(project_id, status, updated_at DESC, number DESC);
DROP INDEX IF EXISTS tickets_updated;
CREATE INDEX IF NOT EXISTS tickets_queue ON tickets({_QUEUE_INDEX});
CREATE INDEX IF NOT EXISTS tickets_project_queue ON tickets(project_id, {_QUEUE_INDEX});
CREATE TABLE IF NOT EXISTS ticket_labels (
    ticket_id TEXT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    PRIMARY KEY(ticket_id, label)
);
CREATE TABLE IF NOT EXISTS ticket_links (
    ticket_id TEXT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(ticket_id, url)
);
CREATE TABLE IF NOT EXISTS docs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    {_AUDIT}
);
CREATE INDEX IF NOT EXISTS docs_project_updated ON docs(project_id, updated_at DESC, id);
CREATE TABLE IF NOT EXISTS comments (
    id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    author TEXT NOT NULL,
    author_login TEXT
);
CREATE INDEX IF NOT EXISTS comments_ticket_created ON comments(ticket_id, created_at, id);
CREATE TABLE IF NOT EXISTS comment_idempotency (
    ticket_id TEXT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    author_login TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL,
    comment_id TEXT NOT NULL REFERENCES comments(id) ON DELETE CASCADE,
    ticket_version INTEGER NOT NULL CHECK (ticket_version > 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (ticket_id, author, author_login, idempotency_key)
);
CREATE INDEX IF NOT EXISTS comment_idempotency_comment ON comment_idempotency(comment_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('ticket_created','ticket_status_changed','ticket_commented','project_deleted')),
    ticket_id TEXT,
    ticket_key TEXT,
    title TEXT NOT NULL,
    project_key TEXT NOT NULL,
    author TEXT NOT NULL,
    author_login TEXT,
    occurred_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    op TEXT NOT NULL,
    version INTEGER,
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_changes_occurred ON task_changes(occurred_at);
CREATE TABLE IF NOT EXISTS task_trash_batches (
    id TEXT PRIMARY KEY,
    root_type TEXT,
    root_id TEXT,
    deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS saved_views (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    filter TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    {_AUDIT}
);
"""
# A row with deleted_at set is trashed: every active read hides it and its descendants.
# Active reads test `+x.deleted_at IS NULL`: the unary + keeps the planner on the list indexes
# instead of the trash index, which every active row matches.
_ADDED_COLUMNS = {
    "events": ("before_status", "after_status", "comment_id"),
    "projects": ("trash_batch_id",),  # projects.deleted_at predates trash
    "arcs": ("deleted_at", "trash_batch_id"),
    "tickets": ("deleted_at", "trash_batch_id"),
    "docs": ("deleted_at", "trash_batch_id"),
    "task_trash_batches": ("deleted_by", "deleted_login"),
}


def _connection():
    db = connect("tasks")
    db.create_function("casefold", 1, str.casefold, deterministic=True)
    return db


def initialize():
    with closing(_connection()) as db, transaction(db, write=True):
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(tickets)")}
        if "arc_id" not in columns:
            db.execute(
                "ALTER TABLE tickets ADD COLUMN arc_id TEXT REFERENCES arcs(id) ON DELETE SET NULL"
            )
        db.execute(
            "CREATE INDEX IF NOT EXISTS tickets_arc_status ON tickets(arc_id, status, updated_at DESC, number DESC)"
        )
        db.execute(
            f"CREATE INDEX IF NOT EXISTS tickets_arc_queue ON tickets(arc_id, {_QUEUE_INDEX})"
        )
        for table, added in _ADDED_COLUMNS.items():
            present = {
                row["name"] for row in db.execute(f"PRAGMA table_xinfo({table})")
            }
            for column in added:
                if column not in present:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
            if "trash_batch_id" in added:
                db.execute(
                    f"CREATE INDEX IF NOT EXISTS {table}_trash ON {table}(deleted_at, trash_batch_id)"
                )


@contextmanager
def _transaction(*, write=False):
    with closing(_connection()) as db, transaction(db, write=write):
        yield db


def _stamp(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _now(previous=None):
    value = datetime.now(UTC)
    if previous is not None:
        value = max(value, datetime.fromisoformat(previous) + timedelta(microseconds=1))
    return _stamp(value)


def _missing(kind, identifier):
    return TaskError(404, f"{kind}_not_found", f"{kind} {identifier} was not found.")


def _required(row, kind, identifier):
    if row is None:
        raise _missing(kind, identifier)
    return row


def _stale(identifier, current):
    return TaskError(
        409,
        "stale_update",
        f"{identifier} changed since you read it; fetch the current resource before retrying.",
        current,
    )


def _check(actual, expected, identifier, current):
    if actual != expected:
        raise _stale(identifier, current())


def _conditional(result, identifier, current):
    if result.rowcount == 0:
        raise _stale(identifier, current())


def _author(name, login):
    return {"name": name, "login": login}


def _audit(row):
    return {
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "created_by": _author(row["created_by"], row["created_login"]),
        "updated_by": _author(row["updated_by"], row["updated_login"]),
    }


def _insert(db, table, values):
    columns = ",".join(values)
    placeholders = ",".join("?" for _ in values)
    db.execute(
        f"INSERT INTO {table}({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )


def _create(db, table, identifier, now, author, values):
    _insert(
        db,
        table,
        {
            **values,
            "id": identifier,
            "created_at": now,
            "updated_at": now,
            "created_by": author.name,
            "updated_by": author.name,
            "created_login": author.login,
            "updated_login": author.login,
        },
    )


def _update(db, table, row, now, author, values, precondition):
    assignments = ",".join(f"{column} = ?" for column in values)
    return db.execute(
        f"""UPDATE {table} SET {assignments}, updated_at = ?, updated_by = ?, updated_login = ?
            WHERE id = ? AND {precondition} = ?""",
        (
            *values.values(),
            now,
            author.name,
            author.login,
            row["id"],
            row[precondition],
        ),
    )


def _page(db, columns, from_sql, where, params, order, limit, offset, serialize):
    source = f"{from_sql} WHERE {' AND '.join(where)}"
    total = db.execute(f"SELECT count(1) {source}", params).fetchone()[0]
    rows = db.execute(
        f"SELECT {columns} {source} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    return {
        "items": [serialize(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _search(where, params, term, *columns):
    if term:
        where.append(
            "("
            + " OR ".join(f"instr(casefold({column}), ?) > 0" for column in columns)
            + ")"
        )
        params.extend([term.casefold()] * len(columns))


_PROJECT_ROW_COLUMNS = """p.id, p.key, p.name, p.description, p.next_ticket_number,
    p.version, p.archived_at, p.deleted_at, p.created_at, p.updated_at,
    p.created_by, p.created_login, p.updated_by, p.updated_login"""
_PROJECT_COLUMNS = f"""{_PROJECT_ROW_COLUMNS},
    (SELECT count(1) FROM tickets WHERE project_id = p.id AND +deleted_at IS NULL) AS ticket_count,
    (SELECT count(1) FROM tickets WHERE project_id = p.id AND +deleted_at IS NULL
        AND status NOT IN ('done','canceled')) AS open_ticket_count,
    (SELECT count(1) FROM docs WHERE project_id = p.id AND +deleted_at IS NULL) AS doc_count,
    (SELECT count(1) FROM arcs WHERE project_id = p.id AND +deleted_at IS NULL) AS arc_count"""


def _project(db, key):
    return _required(
        db.execute(
            f"SELECT {_PROJECT_ROW_COLUMNS} FROM projects p WHERE key = ? AND +deleted_at IS NULL",
            (key,),
        ).fetchone(),
        "project",
        key,
    )


def _project_resource(row):
    return {
        **{
            field: row[field]
            for field in (
                "id",
                "key",
                "name",
                "description",
                "version",
                "ticket_count",
                "open_ticket_count",
                "doc_count",
                "arc_count",
            )
        },
        "archived": row["archived_at"] is not None,
        **_audit(row),
    }


def _project_detail(db, key):
    row = db.execute(
        f"SELECT {_PROJECT_COLUMNS} FROM projects p WHERE p.key = ? AND +p.deleted_at IS NULL",
        (key,),
    ).fetchone()
    return _project_resource(_required(row, "project", key))


def get_project(key):
    with _transaction() as db:
        return _project_detail(db, key)


def list_projects(q, archived, limit, offset):
    where, params = ["+p.deleted_at IS NULL"], []
    if archived != "all":
        where.append(
            "p.archived_at IS NOT NULL"
            if archived == "true"
            else "p.archived_at IS NULL"
        )
    _search(where, params, q, "p.key", "p.name", "p.description")
    with _transaction() as db:
        return _page(
            db,
            _PROJECT_COLUMNS,
            "FROM projects p",
            where,
            params,
            "p.key",
            limit,
            offset,
            _project_resource,
        )


def create_project(payload: ProjectCreate, author: Author):
    with _transaction(write=True) as db:
        key = payload.key
        existing = db.execute(
            "SELECT deleted_at, trash_batch_id FROM projects WHERE key = ?", (key,)
        ).fetchone()
        if existing is not None:
            if existing["trash_batch_id"] is not None:
                raise TaskError(
                    409,
                    "project_key_in_trash",
                    f"project {key} is in trash; restore it or use a different key.",
                )
            if existing["deleted_at"] is not None:
                raise TaskError(
                    409,
                    "retired_project_key",
                    f"project key {key} was deleted and cannot be reused.",
                )
            raise TaskError(
                409,
                "duplicate_project_key",
                f"project key {key} already exists; use a different key.",
            )
        project_id, now = uuid4().hex, _now()
        _create(db, "projects", project_id, now, author, payload.model_dump())
        _change(db, "project", project_id, project_id, "create", now, 1)
        return _project_detail(db, key)


def update_project(key, payload: ProjectPatch, author: Author):
    with _transaction(write=True) as db:
        row = _project(db, key)

        def current():
            return _project_detail(db, key)

        _check(row["version"], payload.version, key, current)
        now = _now(row["updated_at"])
        values = payload.model_dump(exclude_unset=True, exclude={"version", "archived"})
        if payload.archived is not None:
            values["archived_at"] = (
                (row["archived_at"] or now) if payload.archived else None
            )
        values["version"] = row["version"] + 1
        _conditional(
            _update(db, "projects", row, now, author, values, "version"), key, current
        )
        _change(db, "project", row["id"], row["id"], "update", now, values["version"])
        return current()


_PROJECT_REF = "p.id AS ref_id, p.key AS ref_key, p.name AS ref_name"
_ARC_ROW_COLUMNS = """a.id, a.project_id, a.title, a.description, a.status, a.version,
    a.created_at, a.updated_at, a.created_by, a.created_login, a.updated_by, a.updated_login"""
_ARC_COLUMNS = f"""{_ARC_ROW_COLUMNS}, {_PROJECT_REF},
    (SELECT count(1) FROM tickets WHERE arc_id = a.id AND +deleted_at IS NULL
        AND status = 'done') AS progress_done,
    (SELECT count(1) FROM tickets WHERE arc_id = a.id AND +deleted_at IS NULL
        AND status != 'canceled') AS progress_total"""
_ARC_FROM = "FROM arcs a JOIN projects p ON p.id = a.project_id"
_ARC_ACTIVE = "+a.deleted_at IS NULL AND +p.deleted_at IS NULL"


def _arc_resource(row):
    return {
        **{
            field: row[field]
            for field in ("id", "title", "description", "status", "version")
        },
        "progress": {"done": row["progress_done"], "total": row["progress_total"]},
        "project": _project_ref(row),
        **_audit(row),
    }


def _arc(db, arc_id, expected_project=None):
    if not re.fullmatch(r"[0-9a-f]{32}", arc_id):
        raise _missing("arc", arc_id)
    row = db.execute(
        f"SELECT {_ARC_COLUMNS} {_ARC_FROM} WHERE {_ARC_ACTIVE} AND a.id = ?",
        (arc_id,),
    ).fetchone()
    row = _required(row, "arc", arc_id)
    if expected_project is not None and row["project_id"] != expected_project["id"]:
        raise TaskError(
            422,
            "arc_project_mismatch",
            f"arc {arc_id} does not belong to project {expected_project['key']}.",
        )
    return row


def get_arc(arc_id):
    with _transaction() as db:
        return _arc_resource(_arc(db, arc_id))


def list_arcs(project_key, statuses, q, limit, offset):
    with _transaction() as db:
        project = _project(db, project_key)
        where, params = [_ARC_ACTIVE, "a.project_id = ?"], [project["id"]]
        if statuses:
            where.append(f"a.status IN ({','.join('?' for _ in statuses)})")
            params.extend(statuses)
        _search(where, params, q, "a.title", "a.description")
        return _page(
            db,
            _ARC_COLUMNS,
            _ARC_FROM,
            where,
            params,
            f"{_rank('a.status', ARC_STATUSES)}, a.updated_at DESC, a.id",
            limit,
            offset,
            _arc_resource,
        )


def create_arc(project_key, payload: ArcCreate, author: Author):
    with _transaction(write=True) as db:
        project = _project(db, project_key)
        arc_id, now = uuid4().hex, _now()
        _create(
            db,
            "arcs",
            arc_id,
            now,
            author,
            {**payload.model_dump(), "project_id": project["id"]},
        )
        _change(db, "arc", arc_id, project["id"], "create", now, 1)
        return _arc_resource(_arc(db, arc_id))


def update_arc(arc_id, payload: ArcPatch, author: Author):
    with _transaction(write=True) as db:
        row = _arc(db, arc_id)

        def current():
            return _arc_resource(_arc(db, arc_id))

        _check(row["version"], payload.version, arc_id, current)
        values = payload.model_dump(exclude_unset=True, exclude={"version"})
        values["version"] = row["version"] + 1
        now = _now(row["updated_at"])
        _conditional(
            _update(db, "arcs", row, now, author, values, "version"), arc_id, current
        )
        _change(db, "arc", arc_id, row["project_id"], "update", now, values["version"])
        return current()


_HUMAN_KEY = "p.key || '-' || t.number"
_TICKET_ROW_COLUMNS = """t.id, t.project_id, t.arc_id, t.number, t.title, t.body,
    t.status, t.priority, t.version, t.created_at, t.updated_at, t.created_by,
    t.created_login, t.updated_by, t.updated_login"""
_TICKET_FIELDS = f"""{_PROJECT_REF}, {_HUMAN_KEY} AS key,
    (SELECT count(1) FROM comments WHERE ticket_id = t.id) AS comment_count,
    a.id AS arc_ref_id, a.title AS arc_ref_title, a.status AS arc_ref_status"""
# A ticket whose arc is trashed keeps arc_id but reads as unassigned until the arc is restored.
_TICKET_FROM = """FROM tickets t JOIN projects p ON p.id = t.project_id
    LEFT JOIN arcs a ON a.id = t.arc_id AND +a.deleted_at IS NULL"""
_TICKET_ACTIVE = "+t.deleted_at IS NULL AND +p.deleted_at IS NULL"


def _project_ref(row):
    return {part: row[f"ref_{part}"] for part in ("id", "key", "name")}


def _ticket(db, key):
    match = re.fullmatch(r"([A-Z][A-Z0-9]{1,9})-([1-9][0-9]{0,18})", key)
    if not match or int(match[2]) > MAX_INTEGER:
        raise _missing("ticket", key)
    return _required(
        db.execute(
            f"SELECT {_TICKET_ROW_COLUMNS}, {_TICKET_FIELDS} {_TICKET_FROM} WHERE {_TICKET_ACTIVE} AND p.key = ? AND t.number = ?",
            (match[1], int(match[2])),
        ).fetchone(),
        "ticket",
        key,
    )


def _ticket_arc(row):
    return (
        {
            "id": row["arc_ref_id"],
            "title": row["arc_ref_title"],
            "status": row["arc_ref_status"],
        }
        if row["arc_ref_id"] is not None
        else None
    )


def _ticket_resource(db, row, *, full=True):
    value = {
        **{
            field: row[field]
            for field in (
                "id",
                "key",
                "number",
                "title",
                "status",
                "priority",
                "comment_count",
                "version",
                "created_at",
                "updated_at",
            )
        },
        "project": _project_ref(row),
        "arc": _ticket_arc(row),
        "labels": [
            label[0]
            for label in db.execute(
                "SELECT label FROM ticket_labels WHERE ticket_id = ? ORDER BY label",
                (row["id"],),
            )
        ],
    }
    if full:
        value.update(
            body=row["body"],
            links=[
                dict(link)
                for link in db.execute(
                    "SELECT url, title FROM ticket_links WHERE ticket_id = ? ORDER BY rowid",
                    (row["id"],),
                )
            ],
            **_audit(row),
        )
    return value


def get_ticket(key):
    with _transaction() as db:
        return _ticket_resource(db, _ticket(db, key))


_CURSOR_KEYS = ("status_key", "priority_key", "created_at", "id")
# Done and canceled tickets stay in the active view for this long after their last update.
ACTIVE_HORIZON = timedelta(days=7)


_STATUS_KEY, _PRIORITY_KEY = _queue_keys("t.")
_QUEUE_KEY = f"({_STATUS_KEY}, {_PRIORITY_KEY}, t.created_at, t.id)"


def list_tickets(
    project, statuses, priorities, labels, arc, q, view, cursor, limit, ids
):
    """One page in queue order. An insert never duplicates or skips a row within a walk;
    a status or priority change during a walk can move a ticket across the cursor."""
    where, params = [_TICKET_ACTIVE], []
    cutoff = cursor[4] if cursor else _stamp(datetime.now(UTC) - ACTIVE_HORIZON)
    with _transaction() as db:
        if project is None:
            where.append("p.archived_at IS NULL")
        else:
            project_row = _project(db, project)
            where.append("t.project_id = ?")
            params.append(project_row["id"])
        if arc == "none":
            where.append("a.id IS NULL")
        elif arc is not None:
            arc_row = _arc(db, arc, project_row if project is not None else None)
            where.append("t.arc_id = ?")
            params.append(arc_row["id"])
        for field, choices in (("status", statuses), ("priority", priorities)):
            if choices:
                where.append(f"t.{field} IN ({','.join('?' for _ in choices)})")
                params.extend(choices)
        if view == "active":
            where.append("(t.status NOT IN ('done','canceled') OR t.updated_at >= ?)")
            params.append(cutoff)
        elif view == "history":
            where.append("t.status IN ('done','canceled') AND t.updated_at < ?")
            params.append(cutoff)
        for label in set(labels):
            where.append(
                "EXISTS (SELECT 1 FROM ticket_labels WHERE ticket_id = t.id AND label = ?)"
            )
            params.append(label)
        _search(where, params, q, _HUMAN_KEY, "t.title", "t.body")
        if ids:
            where.append(f"t.id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        if cursor:
            where.append(f"{_QUEUE_KEY} < (?, ?, ?, ?)")
            params.extend(cursor[:4])
        rows = db.execute(
            f"""SELECT t.id, t.arc_id, t.number, t.title, t.status, t.priority, t.version,
                t.created_at, t.updated_at, {_STATUS_KEY} AS status_key,
                {_PRIORITY_KEY} AS priority_key, {_TICKET_FIELDS} {_TICKET_FROM}
                WHERE {" AND ".join(where)}
                ORDER BY {_STATUS_KEY} DESC, {_PRIORITY_KEY} DESC,
                    t.created_at DESC, t.id DESC LIMIT ?""",
            (*params, limit + 1),
        ).fetchall()
        items, has_more = rows[:limit], len(rows) > limit
        return {
            "items": [_ticket_resource(db, row, full=False) for row in items],
            "next_cursor": (
                ticket_cursor(*(items[-1][key] for key in _CURSOR_KEYS), cutoff)
                if has_more
                else None
            ),
            "has_more": has_more,
        }


def _replace_labels(db, ticket_id, labels):
    db.execute("DELETE FROM ticket_labels WHERE ticket_id = ?", (ticket_id,))
    db.executemany(
        "INSERT INTO ticket_labels(ticket_id, label) VALUES (?, ?)",
        ((ticket_id, label) for label in set(labels)),
    )


def _replace_links(db, ticket_id, links):
    db.execute("DELETE FROM ticket_links WHERE ticket_id = ?", (ticket_id,))
    db.executemany(
        "INSERT INTO ticket_links(ticket_id, url, title) VALUES (?, ?, ?)",
        ((ticket_id, link.url, link.title) for link in links),
    )


def create_ticket(project_key, payload: TicketCreate, author: Author):
    with _transaction(write=True) as db:
        project = _project(db, project_key)
        if payload.arc_id is not None:
            _arc(db, payload.arc_id, project)
        number = project["next_ticket_number"]
        key, ticket_id, now = f"{project_key}-{number}", uuid4().hex, _now()
        db.execute(
            "UPDATE projects SET next_ticket_number = next_ticket_number + 1 WHERE id = ?",
            (project["id"],),
        )
        _create(
            db,
            "tickets",
            ticket_id,
            now,
            author,
            {
                **payload.model_dump(exclude={"labels", "links"}),
                "project_id": project["id"],
                "number": number,
            },
        )
        _replace_labels(db, ticket_id, payload.labels)
        _replace_links(db, ticket_id, payload.links)
        _change(db, "ticket", ticket_id, project["id"], "create", now, 1)
        _event(
            db,
            "ticket_created",
            f"created {key}: {payload.title}",
            project_key,
            author,
            now,
            ticket_id,
            key,
        )
        return _ticket_resource(db, _ticket(db, key))


def update_ticket(key, payload: TicketPatch, author: Author):
    with _transaction(write=True) as db:
        _patch_ticket(db, _ticket(db, key), payload, author)
        return _ticket_resource(db, _ticket(db, key))


def _patch_ticket(db, row, payload: TicketPatch, author: Author):
    """Every ticket update: precondition, arc rule, one version bump, change row, and event."""
    key = row["key"]
    _check(row["version"], payload.version, key, lambda: _ticket_resource(db, row))
    if "arc_id" in payload.model_fields_set and payload.arc_id is not None:
        project = {"id": row["project_id"], "key": row["ref_key"]}
        _arc(db, payload.arc_id, project)
    now = _now(row["updated_at"])
    values = payload.model_dump(
        exclude_unset=True, exclude={"version", "labels", "links"}
    )
    values["version"] = row["version"] + 1
    result = _update(db, "tickets", row, now, author, values, "version")
    _conditional(result, key, lambda: _ticket_resource(db, _ticket(db, key)))
    if payload.labels is not None:
        _replace_labels(db, row["id"], payload.labels)
    if payload.links is not None:
        _replace_links(db, row["id"], payload.links)
    _change(
        db, "ticket", row["id"], row["project_id"], "update", now, values["version"]
    )
    if payload.status is not None and payload.status != row["status"]:
        _event(
            db,
            "ticket_status_changed",
            f"moved {key} to {payload.status}: {values.get('title', row['title'])}",
            row["ref_key"],
            author,
            now,
            row["id"],
            key,
            before_status=row["status"],
            after_status=payload.status,
        )


def bulk_edit_tickets(edit: TicketBulkEdit, author: Author):
    """All or nothing: in one write transaction, apply the changes to each ticket exactly as
    update_ticket would. If any ticket is missing, stale, or invalid, roll back every write and
    raise the first refusal's status with each ticket's outcome. A retry after success is
    refused as conflicts, because every precondition names a version the first request replaced."""
    with _transaction(write=True) as db:
        outcomes, refusals = [], []
        for item in edit.tickets:
            try:
                row = _ticket(db, item.key)
                patch = _bulk_patch(db, row, item.version, edit.changes)
                _patch_ticket(db, row, patch, author)
                outcomes.append({"key": item.key, "outcome": "updated"})
            except TaskError as exc:
                outcome = {409: "conflict", 404: "not_found"}.get(exc.status, "invalid")
                body = dict(exc.body)
                if body.get("current"):
                    # A 200-ticket refusal must not echo every ticket body.
                    body["current"] = {
                        k: v for k, v in body["current"].items() if k != "body"
                    }
                outcomes.append({"key": item.key, "outcome": outcome, **body})
                refusals.append(exc)
        if refusals:
            raise _bulk_refusal(outcomes, refusals)
        for item in outcomes:
            item["ticket"] = _ticket_resource(db, _ticket(db, item["key"]))
        return {"items": outcomes}


def _bulk_refusal(outcomes, refusals):
    """The first refusal's status and code, naming each failed ticket; nothing was applied."""
    failed = [i for i in outcomes if i["outcome"] != "updated"]
    for item in outcomes:
        if item["outcome"] == "updated":
            item["outcome"] = "not_applied"
    return TaskError(
        refusals[0].status,
        refusals[0].body["code"],
        ", ".join(f"{i['key']} {i['outcome']}" for i in failed)
        + "; no ticket was changed.",
        items=outcomes,
    )


def _bulk_patch(db, row, version, changes: BulkTicketChanges):
    """This ticket's TicketPatch, so bulk edits obey every single-update rule."""
    fields = changes.model_dump(
        exclude_unset=True, exclude={"add_labels", "remove_labels"}
    )
    if changes.add_labels or changes.remove_labels:
        labels = {
            label[0]
            for label in db.execute(
                "SELECT label FROM ticket_labels WHERE ticket_id = ?", (row["id"],)
            )
        }
        fields["labels"] = sorted(
            labels - set(changes.remove_labels or ()) | set(changes.add_labels or ())
        )
    try:
        return TicketPatch.model_validate({"version": version, **fields})
    except ValidationError as exc:
        detail = "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()
        )
        raise TaskError(422, "invalid_request", detail) from None


_DOC_ROW_COLUMNS = """d.id, d.project_id, d.title, d.body, d.created_at, d.updated_at,
    d.created_by, d.created_login, d.updated_by, d.updated_login"""
_DOC_COLUMNS = f"{_DOC_ROW_COLUMNS}, {_PROJECT_REF}"
_DOC_FROM = "FROM docs d JOIN projects p ON p.id = d.project_id"
_DOC_ACTIVE = "+d.deleted_at IS NULL AND +p.deleted_at IS NULL"


def _doc(db, doc_id):
    return _required(
        db.execute(
            f"SELECT {_DOC_COLUMNS} {_DOC_FROM} WHERE {_DOC_ACTIVE} AND d.id = ?",
            (doc_id,),
        ).fetchone(),
        "doc",
        doc_id,
    )


def _doc_resource(row):
    return {
        "id": row["id"],
        "title": row["title"],
        "body": row["body"],
        "project": _project_ref(row),
        **_audit(row),
    }


def list_docs(project_key, q, limit, offset):
    with _transaction() as db:
        project = _project(db, project_key)
        where, params = [_DOC_ACTIVE, "d.project_id = ?"], [project["id"]]
        _search(where, params, q, "d.title", "d.body")
        return _page(
            db,
            _DOC_COLUMNS,
            _DOC_FROM,
            where,
            params,
            "d.updated_at DESC, d.id",
            limit,
            offset,
            _doc_resource,
        )


def get_doc(doc_id):
    with _transaction() as db:
        return _doc_resource(_doc(db, doc_id))


def create_doc(project_key, payload: DocCreate, author: Author):
    with _transaction(write=True) as db:
        project = _project(db, project_key)
        doc_id, now = uuid4().hex, _now()
        _create(
            db,
            "docs",
            doc_id,
            now,
            author,
            {**payload.model_dump(), "project_id": project["id"]},
        )
        _change(db, "doc", doc_id, project["id"], "create", now)
        return _doc_resource(_doc(db, doc_id))


def update_doc(doc_id, payload: DocPatch, author: Author):
    with _transaction(write=True) as db:
        row = _doc(db, doc_id)
        _check(
            row["updated_at"], payload.updated_at, doc_id, lambda: _doc_resource(row)
        )
        values = payload.model_dump(exclude_unset=True, exclude={"updated_at"})
        now = _now(row["updated_at"])
        result = _update(db, "docs", row, now, author, values, "updated_at")
        _conditional(result, doc_id, lambda: _doc_resource(_doc(db, doc_id)))
        _change(db, "doc", doc_id, row["project_id"], "update", now)
        return _doc_resource(_doc(db, doc_id))


def _comment_resource(row):
    return {
        "id": row["id"],
        "body": row["body"],
        "created_at": row["created_at"],
        "author": _author(row["author"], row["author_login"]),
    }


def list_comments(key, limit, offset):
    with _transaction() as db:
        row = _ticket(db, key)
        return _page(
            db,
            "id, ticket_id, body, created_at, author, author_login",
            "FROM comments",
            ["ticket_id = ?"],
            [row["id"]],
            "created_at, id",
            limit,
            offset,
            _comment_resource,
        )


def add_comment(key, body, author: Author, idempotency_key: str | None = None):
    with _transaction(write=True) as db:
        row = _ticket(db, key)
        author_login = author.login or ""
        if idempotency_key is not None:
            existing = db.execute(
                """SELECT c.id, c.ticket_id, c.body, c.created_at, c.author, c.author_login,
                          ci.ticket_version
                   FROM comment_idempotency ci
                   JOIN comments c ON c.id = ci.comment_id
                   WHERE ci.ticket_id = ?
                     AND ci.author = ?
                     AND ci.author_login = ?
                     AND ci.idempotency_key = ?""",
                (row["id"], author.name, author_login, idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["body"] != body:
                    raise TaskError(
                        409,
                        "idempotency_conflict",
                        "idempotency-key was already used for a different comment.",
                    )
                return {
                    "comment": _comment_resource(existing),
                    "ticket_version": existing["ticket_version"],
                }
        now = _now()
        comment = {
            "id": uuid4().hex,
            "ticket_id": row["id"],
            "body": body,
            "created_at": now,
            "author": author.name,
            "author_login": author.login,
        }
        _insert(db, "comments", comment)
        version = row["version"] + 1
        if idempotency_key is not None:
            _insert(
                db,
                "comment_idempotency",
                {
                    "ticket_id": row["id"],
                    "author": author.name,
                    "author_login": author_login,
                    "idempotency_key": idempotency_key,
                    "comment_id": comment["id"],
                    "ticket_version": version,
                    "created_at": now,
                },
            )
        db.execute("UPDATE tickets SET version = ? WHERE id = ?", (version, row["id"]))
        _change(db, "comment", comment["id"], row["project_id"], "create", now)
        _change(db, "ticket", row["id"], row["project_id"], "update", now, version)
        _event(
            db,
            "ticket_commented",
            f"commented on {key}: {row['title']}",
            row["ref_key"],
            author,
            now,
            row["id"],
            key,
            comment_id=comment["id"],
        )
        return {"comment": _comment_resource(comment), "ticket_version": version}


_VIEW_COLUMNS = """id, name, filter, version, created_at, updated_at,
    created_by, created_login, updated_by, updated_login"""


def _view(db, ref):
    """A saved view by ID, or else by name in any case."""
    row = db.execute(
        f"""SELECT {_VIEW_COLUMNS} FROM saved_views WHERE id = ? OR name_key = ?
            ORDER BY id = ? DESC LIMIT 1""",
        (ref, view_name_key(ref), ref),
    ).fetchone()
    return _required(row, "view", ref)


def _view_resource(row):
    view_filter = ViewFilter.model_validate_json(row["filter"])
    return {
        "id": row["id"],
        "name": row["name"],
        "filter": view_filter.model_dump(),
        "query": view_filter.list_query(),
        "url": view_filter.url(),
        "version": row["version"],
        **_audit(row),
    }


def _view_name_key(db, name, view_id=""):
    key = view_name_key(name)
    taken = db.execute(
        "SELECT 1 FROM saved_views WHERE name_key = ? AND id != ?", (key, view_id)
    ).fetchone()
    if taken or key in BUILT_IN_VIEWS:
        raise TaskError(
            409,
            "duplicate_view_name",
            f"a view named {name} already exists; choose another name.",
        )
    return key


def list_views(q, limit, offset):
    where, params = ["1"], []
    _search(where, params, q, "name")
    with _transaction() as db:
        return _page(
            db,
            _VIEW_COLUMNS,
            "FROM saved_views",
            where,
            params,
            "name_key, id",
            limit,
            offset,
            _view_resource,
        )


def get_view(ref):
    with _transaction() as db:
        return _view_resource(_view(db, ref))


# Saved views belong to no project: their change rows carry an empty project_id. They are not
# activity, so they write no `events` row (its kinds are a closed set the activity poller reads).
def create_view(payload: ViewCreate, author: Author):
    with _transaction(write=True) as db:
        key = _view_name_key(db, payload.name)
        view_id, now = uuid4().hex, _now()
        values = {"name": payload.name, "name_key": key}
        _create(
            db,
            "saved_views",
            view_id,
            now,
            author,
            values | {"filter": payload.filter.canonical()},
        )
        _change(db, "view", view_id, "", "create", now, 1)
        return _view_resource(_view(db, view_id))


def update_view(ref, payload: ViewPatch, author: Author):
    with _transaction(write=True) as db:
        row = _view(db, ref)

        def current():
            return _view_resource(_view(db, row["id"]))

        _check(row["version"], payload.version, ref, current)
        values = {"version": row["version"] + 1}
        if payload.name is not None:
            values |= {
                "name": payload.name,
                "name_key": _view_name_key(db, payload.name, row["id"]),
            }
        if payload.filter is not None:
            values["filter"] = payload.filter.canonical()
        now = _now(row["updated_at"])
        _conditional(
            _update(db, "saved_views", row, now, author, values, "version"),
            ref,
            current,
        )
        _change(db, "view", row["id"], "", "update", now, values["version"])
        return current()


def delete_view(ref, version):
    with _transaction(write=True) as db:
        row = _view(db, ref)
        _check(row["version"], version, ref, lambda: _view_resource(row))
        db.execute("DELETE FROM saved_views WHERE id = ?", (row["id"],))
        _change(db, "view", row["id"], "", "delete", _now())


# Trash: one delete is one batch. A batch owns the rows it marked; rows trashed earlier keep
# their own batch, so restore and purge touch only owned rows. Nothing renames: titles may
# duplicate, and a trashed project keeps its unique key. Events stay until purge.
TRASH_DAYS = 30
_TRASH_TABLES = (  # purge order: children before the project they reference
    ("ticket", "tickets", "project_id"),
    ("doc", "docs", "project_id"),
    ("arc", "arcs", "project_id"),
    ("project", "projects", "id"),
)


def _owned(batch):
    return f"deleted_at IS NOT NULL AND trash_batch_id = {batch}"  # the {table}_trash index


_OWNED = _owned("?")
_TRASH_ENTRIES = f"""SELECT b.id, b.root_type, b.root_id, b.deleted_at, b.deleted_by,
    b.deleted_login,
    coalesce(a.title, t.title, d.title, p.name) AS title,
    CASE b.root_type WHEN 'project' THEN p.key WHEN 'ticket' THEN p.key || '-' || t.number
        END AS key,
    {_PROJECT_REF},
    (SELECT count(1) FROM arcs WHERE {_owned("b.id")}) AS arc_count,
    (SELECT count(1) FROM tickets WHERE {_owned("b.id")}) AS ticket_count,
    (SELECT count(1) FROM docs WHERE {_owned("b.id")}) AS doc_count
    FROM task_trash_batches b
    LEFT JOIN arcs a ON b.root_type = 'arc' AND a.id = b.root_id
    LEFT JOIN tickets t ON b.root_type = 'ticket' AND t.id = b.root_id
    LEFT JOIN docs d ON b.root_type = 'doc' AND d.id = b.root_id
    JOIN projects p ON p.id = coalesce(a.project_id, t.project_id, d.project_id, b.root_id)"""


def _trash_resource(row):
    return {
        **{
            field: row[field]
            for field in ("id", "root_type", "root_id", "deleted_at", "title", "key")
        },
        "deleted_by": (
            _author(row["deleted_by"], row["deleted_login"])
            if row["deleted_by"] is not None
            else None  # batches made before trash recorded its author
        ),
        "project": _project_ref(row),
        "counts": {
            "arcs": row["arc_count"],
            "tickets": row["ticket_count"],
            "docs": row["doc_count"],
        },
    }


def _trash_entry(db, batch_id):
    row = db.execute(f"{_TRASH_ENTRIES} WHERE b.id = ?", (batch_id,)).fetchone()
    return _trash_resource(_required(row, "trash_batch", batch_id))


def _batch_changes(db, batch_id, op, now):
    for entity_type, table, project in _TRASH_TABLES:
        version = "NULL" if table == "docs" else "version"  # docs have no version
        _changes(
            db,
            entity_type,
            op,
            f"SELECT id, {project} AS project_id, {version} AS version FROM {table} WHERE {_OWNED}",
            (batch_id,),
            now,
        )


def _trash(db, root_type, root_id, author):
    batch_id, now = uuid4().hex, _now()
    _insert(
        db,
        "task_trash_batches",
        {
            "id": batch_id,
            "root_type": root_type,
            "root_id": root_id,
            "deleted_at": now,
            "deleted_by": author.name,
            "deleted_login": author.login,
        },
    )
    mark = "SET deleted_at = ?, trash_batch_id = ? WHERE deleted_at IS NULL AND"
    if root_type == "project":
        for _, table, _ in _TRASH_TABLES[:-1]:
            db.execute(
                f"UPDATE {table} {mark} project_id = ?", (now, batch_id, root_id)
            )
    db.execute(
        f"UPDATE {root_type}s {mark} id = ?",
        (now, batch_id, root_id),
    )
    _batch_changes(db, batch_id, "trash", now)
    return _trash_entry(db, batch_id)


def trash_project(key, version, author: Author):
    with _transaction(write=True) as db:
        row = _project(db, key)
        _check(row["version"], version, key, lambda: _project_detail(db, key))
        entry = _trash(db, "project", row["id"], author)
        _event(
            db,
            "project_deleted",
            f"moved project {key} to trash",
            key,
            author,
            entry["deleted_at"],
        )
        return entry


def trash_arc(arc_id, version, author: Author):
    with _transaction(write=True) as db:
        row = _arc(db, arc_id)
        _check(row["version"], version, arc_id, lambda: _arc_resource(row))
        return _trash(db, "arc", row["id"], author)


def trash_ticket(key, version, author: Author):
    with _transaction(write=True) as db:
        row = _ticket(db, key)
        _check(row["version"], version, key, lambda: _ticket_resource(db, row))
        return _trash(db, "ticket", row["id"], author)


def trash_doc(doc_id, updated_at, author: Author):
    with _transaction(write=True) as db:
        row = _doc(db, doc_id)
        _check(row["updated_at"], updated_at, doc_id, lambda: _doc_resource(row))
        return _trash(db, "doc", row["id"], author)


def list_trash(q, limit, offset):
    """Every batch, nested older batches included, grouped by project and then root type."""
    where, params = ["1"], []
    _search(where, params, q, "title", "coalesce(key, '')", "ref_key", "ref_name")
    with _transaction() as db:
        return _page(
            db,
            "*",
            f"FROM ({_TRASH_ENTRIES})",
            where,
            params,
            """ref_key, CASE root_type WHEN 'project' THEN 0 WHEN 'arc' THEN 1
                WHEN 'ticket' THEN 2 ELSE 3 END, deleted_at DESC, id""",
            limit,
            offset,
            _trash_resource,
        )


def restore_trash(batch_id):
    """Clear only this batch's rows and return the restored identity, which never changes."""
    with _transaction(write=True) as db:
        entry = _trash_entry(db, batch_id)
        project = entry["project"]
        if (
            entry["root_type"] != "project"
            and db.execute(
                "SELECT deleted_at FROM projects WHERE id = ?", (project["id"],)
            ).fetchone()["deleted_at"]
        ):
            raise TaskError(
                409,
                "project_in_trash",
                f"project {project['key']} is in trash; restore it first.",
            )
        now = _now()
        _batch_changes(db, batch_id, "restore", now)
        for _, table, _ in _TRASH_TABLES:
            db.execute(
                f"UPDATE {table} SET deleted_at = NULL, trash_batch_id = NULL WHERE {_OWNED}",
                (batch_id,),
            )
        db.execute("DELETE FROM task_trash_batches WHERE id = ?", (batch_id,))
        return {
            "root_type": entry["root_type"],
            "id": entry["root_id"],
            "key": entry["key"],
            "title": entry["title"],
            "project": project,
        }


def purge_trash_batch(batch_id):
    """Delete only this batch's rows and the events of its tickets (and project). A purged
    project stays a retired key, like a hard-deleted one."""
    with _transaction(write=True) as db:
        entry = _trash_entry(db, batch_id)
        root_type, root_id = entry["root_type"], entry["root_id"]
        if (
            root_type == "project"
            and db.execute(
                """SELECT 1 FROM arcs WHERE project_id = :p AND trash_batch_id IS NOT :b
                UNION ALL SELECT 1 FROM tickets WHERE project_id = :p AND trash_batch_id IS NOT :b
                UNION ALL SELECT 1 FROM docs WHERE project_id = :p AND trash_batch_id IS NOT :b""",
                {"p": root_id, "b": batch_id},
            ).fetchone()
        ):
            raise TaskError(
                409,
                "trash_conflict",
                "items trashed earlier are inside it; purge or restore them first.",
            )
        now = _now()
        _batch_changes(db, batch_id, "purge", now)
        db.execute(
            f"DELETE FROM events WHERE ticket_id IN (SELECT id FROM tickets WHERE {_OWNED})",
            (batch_id,),
        )
        if root_type == "project":
            db.execute(
                "DELETE FROM events WHERE project_key = ?", (entry["project"]["key"],)
            )
        for _, table, _ in _TRASH_TABLES[:-1]:
            db.execute(f"DELETE FROM {table} WHERE {_OWNED}", (batch_id,))
        db.execute(
            f"UPDATE projects SET trash_batch_id = NULL WHERE {_OWNED}", (batch_id,)
        )
        db.execute("DELETE FROM task_trash_batches WHERE id = ?", (batch_id,))


PURGE_GROUP = 100


def purge_trash(now=None):
    """Purge batches older than the trash window, oldest first so an earlier child batch goes
    before the parent batch that contains it. Not scheduled until purge is activated."""
    cutoff = _stamp((now or datetime.now(UTC)) - timedelta(days=TRASH_DAYS))
    purged = skipped = failed = 0
    after = ("", "")
    while True:
        with _transaction() as db:
            due = db.execute(
                """SELECT deleted_at, id FROM task_trash_batches
                    WHERE deleted_at <= ? AND (deleted_at, id) > (?, ?)
                    ORDER BY deleted_at, id LIMIT ?""",
                (cutoff, *after, PURGE_GROUP),
            ).fetchall()
        if not due:
            break
        after = tuple(due[-1])
        for _, batch_id in due:
            try:
                purge_trash_batch(batch_id)
                purged += 1
            except (TaskError, DatabaseBusy, sqlite3.Error) as error:
                if getattr(error, "body", {}).get("code") == "trash_batch_not_found":
                    skipped += 1  # restored or purged since the read
                    continue
                failed += 1
                logging.getLogger(__name__).exception(
                    "cannot purge task trash batch %s", batch_id
                )
    logging.getLogger(__name__).info(
        "purged %d task trash batches; %d skipped; %d failed", purged, skipped, failed
    )
    return {"purged": purged, "skipped": skipped, "failed": failed}


# The cache change feed, separate from the activity outbox (`events`): every mutation appends one
# row per entity it creates, updates or deletes, in the mutation's own transaction.
_CHANGE_COLUMNS = "entity_type, entity_id, project_id, op, version, occurred_at"


def _change(db, entity_type, entity_id, project_id, op, now, version=None):
    db.execute(
        f"INSERT INTO task_changes({_CHANGE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)",
        (entity_type, entity_id, project_id, op, version, now),
    )


def _changes(db, entity_type, op, source, params, now):
    """One row per entity `source` selects (id, project_id[, version]): cascades and bulk work."""
    version = "version" if op in ("update", "restore") else "NULL"
    db.execute(
        f"""INSERT INTO task_changes({_CHANGE_COLUMNS})
            SELECT ?, id, project_id, ?, {version}, ? FROM ({source}) ORDER BY id""",
        (entity_type, op, now, *params),
    )


def _high_water(db):
    row = db.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'task_changes'"
    ).fetchone()
    return row[0] if row else 0


def list_changes(after, limit):
    """Changes after a cursor, oldest first. Without a cursor, or when rows after it were pruned
    (or it is ahead of every issued id), return the high-water cursor to start from."""
    with _transaction() as db:
        high = _high_water(db)
        oldest = db.execute("SELECT min(id) FROM task_changes").fetchone()[0]
        reset = after is not None and not (oldest or high + 1) - 1 <= after <= high
        if after is None or reset:
            return {
                "items": [],
                "next_cursor": high,
                "has_more": False,
                "reset_required": reset,
            }
        rows = db.execute(
            f"SELECT id, {_CHANGE_COLUMNS} FROM task_changes WHERE id > ? ORDER BY id LIMIT ?",
            (after, limit + 1),
        ).fetchall()
    items = [dict(row) for row in rows[:limit]]
    return {
        "items": items,
        "next_cursor": items[-1]["id"] if items else after,
        "has_more": len(rows) > limit,
        "reset_required": False,
    }


CHANGE_RETENTION = timedelta(days=7)
PRUNE_BATCH = 500


def prune_changes():
    """Delete changes older than the retention, oldest first so the retained ids stay contiguous.
    Each short batch takes the write lock without waiting; a busy database ends the run."""
    cutoff = _stamp(datetime.now(UTC) - CHANGE_RETENTION)
    deleted = 0
    try:
        while True:
            with closing(_connection()) as db:
                db.execute("PRAGMA busy_timeout = 0")
                with transaction(db, write=True):
                    through = db.execute(
                        "SELECT max(id) FROM task_changes WHERE occurred_at < ?",
                        (cutoff,),
                    ).fetchone()[0]
                    if through is None:
                        return deleted
                    count = db.execute(
                        """DELETE FROM task_changes WHERE id IN
                            (SELECT id FROM task_changes WHERE id <= ? ORDER BY id LIMIT ?)""",
                        (through, PRUNE_BATCH),
                    ).rowcount
            deleted += count
            if count < PRUNE_BATCH:
                return deleted
            # Let a waiting writer take the lock before the next batch.
            sleep(0.01)
    except DatabaseBusy:
        logging.getLogger(__name__).info("task change pruning yielded to a writer")
        return deleted


def _event(
    db,
    kind,
    title,
    project_key,
    author,
    now,
    ticket_id=None,
    ticket_key=None,
    *,
    before_status=None,
    after_status=None,
    comment_id=None,
):
    db.execute(
        """INSERT INTO events(kind, ticket_id, ticket_key, title, project_key, author, author_login, occurred_at,
            before_status, after_status, comment_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            kind,
            ticket_id,
            ticket_key,
            title,
            project_key,
            author.name,
            author.login,
            now,
            before_status,
            after_status,
            comment_id,
        ),
    )


_EVENT_COLUMNS = """id, kind, ticket_id, ticket_key, title, project_key, author,
    author_login, occurred_at, before_status, after_status"""


def list_events(after, limit):
    with _transaction() as db:
        rows = db.execute(
            f"SELECT {_EVENT_COLUMNS} FROM events WHERE id > ? ORDER BY id LIMIT ?",
            (after, limit + 1),
        ).fetchall()
    items = []
    for row in rows[:limit]:
        project, ticket = row["project_key"], row["ticket_key"]
        url = (
            f"/tasks?view=tickets&project={project}&id={ticket}"
            if ticket
            else f"/tasks?view=projects&q={project}"
        )
        items.append(
            {
                **{
                    field: row[field]
                    for field in (
                        "id",
                        "kind",
                        "ticket_key",
                        "title",
                        "project_key",
                        "occurred_at",
                        "before_status",
                        "after_status",
                    )
                },
                "url": url,
                "author": _author(row["author"], row["author_login"]),
            }
        )
    return {
        "events": items,
        "next_after": items[-1]["id"] if items else after,
        "has_more": len(rows) > limit,
    }


def event_context(sequence):
    with _transaction() as db:
        row = _required(
            db.execute(
                f"""SELECT t.id, t.title, t.body, t.status, t.priority, {_PROJECT_REF},
                    {_HUMAN_KEY} AS key, a.id AS arc_ref_id, a.title AS arc_ref_title,
                    a.status AS arc_ref_status, e.kind, e.before_status, e.after_status, e.comment_id
                    {_TICKET_FROM} JOIN events e ON e.ticket_id = t.id
                    WHERE e.id = ? AND {_TICKET_ACTIVE}""",
                (sequence,),
            ).fetchone(),
            "ticket",
            "for this event",
        )
        budget = DetailBudget()
        comments = []
        try:
            budget.add(row["body"])
            for comment in db.execute(
                """SELECT id, body, created_at, author, author_login FROM comments
                   WHERE ticket_id = ? ORDER BY created_at, id""",
                (row["id"],),
            ):
                budget.add(comment["body"], item=True)
                comments.append(
                    {
                        **_comment_resource(comment),
                        "event": comment["id"] == row["comment_id"],
                    }
                )
        except DetailTooLarge:
            raise TaskError(
                413,
                "detail_too_large",
                "Ticket context is too large to display safely.",
            ) from None
        return {
            "ticket": {
                **{
                    field: row[field]
                    for field in ("key", "title", "status", "priority")
                },
                "project": _project_ref(row),
                "arc": _ticket_arc(row),
                "body": row["body"],
            },
            "kind": row["kind"],
            "before_status": row["before_status"],
            "after_status": row["after_status"],
            "comment_id": row["comment_id"],
            "comments": comments,
        }
