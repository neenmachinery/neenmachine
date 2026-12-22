"""Reader notes on pages: the one owner of note rules over artifacts.db.

A note belongs to one page (deleted with it), names the version it was written on, and is open
until resolved, optionally in the version that fixed it. Its id is never reused, so it doubles
as the agents' cursor. Request shapes are validated in app.py; these rules need the database.
"""

import sqlite3

from nm_core.db import transaction

from .pages import PageNotFound
from .storage import _created_at, append_activity_event, normalize_activity_author

MAX_NOTES_PER_PAGE = 500
_COLUMNS = """n.id, n.page_id, n.version, n.section, n.media, n.at, n.body, n.author,
    n.created_at, n.resolved_at, n.resolved_by, n.resolved_version,
    p.title AS page_title, p.last_version AS current_version"""
_SELECT = f"SELECT {_COLUMNS} FROM page_notes n JOIN pages p ON p.id = n.page_id"


class NoteNotFound(Exception):
    pass


class NoteConflict(Exception):
    pass


class InvalidNote(ValueError):
    pass


def _note(row):
    return dict(row) | {"status": "open" if row["resolved_at"] is None else "resolved"}


def _get(db: sqlite3.Connection, id: int):
    row = db.execute(f"{_SELECT} WHERE n.id = ?", (id,)).fetchone()
    if row is None:
        raise NoteNotFound
    return row


def _high_water(db: sqlite3.Connection) -> int:
    row = db.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'page_notes'"
    ).fetchone()
    return row[0] if row else 0


def add(db, page_id, version, section, media, at, body, author):
    """A new open note; version defaults to the page's current one."""
    author_obj = normalize_activity_author(author)
    author_name = author_obj.name if author_obj is not None else None
    with transaction(db, write=True):
        page = db.execute(
            "SELECT title, last_version FROM pages WHERE id = ?", (page_id,)
        ).fetchone()
        if page is None:
            raise PageNotFound
        current = page["last_version"]
        if version is None:
            version = current
        elif not 1 <= version <= current:
            raise InvalidNote(f"version: use 1–{current}")
        (count,) = db.execute(
            "SELECT count(*) FROM page_notes WHERE page_id = ?", (page_id,)
        ).fetchone()
        if count >= MAX_NOTES_PER_PAGE:
            raise NoteConflict(
                f"this page has {MAX_NOTES_PER_PAGE} notes; resolve and delete some first"
            )
        id = db.execute(
            """INSERT INTO page_notes (page_id, version, section, media, at, body, author,
               created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (page_id, version, section, media, at, body, author_name, _created_at()),
        ).lastrowid
        append_activity_event(
            db,
            kind="page_noted",
            object_id=page_id,
            object_title=page["title"],
            author=author_obj,
            version=version,
            note_id=id,
            body=body,
        )
        return _note(_get(db, id))


def list_notes(db, after, page_id, open_only, limit):
    """Notes with id above the cursor, oldest first.

    A cursor above every id ever issued (the database was restored from a backup) gets
    reset_required and next_after 0: the agent starts again from 0.
    """
    with transaction(db):
        if after > _high_water(db):
            return {
                "notes": [],
                "next_after": 0,
                "has_more": False,
                "reset_required": True,
            }
        where, params = ["n.id > ?"], [after]
        if page_id is not None:
            where.append("n.page_id = ?")
            params.append(page_id)
        if open_only:
            where.append("n.resolved_at IS NULL")
        rows = db.execute(
            f"{_SELECT} WHERE {' AND '.join(where)} ORDER BY n.id LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
    notes = [_note(row) for row in rows[:limit]]
    return {
        "notes": notes,
        "next_after": notes[-1]["id"] if notes else after,
        "has_more": len(rows) > limit,
        "reset_required": False,
    }


def _owned(db, id, page_id):
    row = _get(db, id)
    if page_id is not None and row["page_id"] != page_id:
        raise NoteConflict(f"note {id} is on another page")
    return row


def resolve(db, id, version, by, page_id=None):
    """Mark resolved, fixed in version (or without a new version when None).

    Resolving a resolved note again keeps its time, records who resolved it, and keeps the
    recorded version unless a new one is given.
    """
    with transaction(db, write=True):
        row = _owned(db, id, page_id)
        if (
            version is not None
            and not row["version"] <= version <= row["current_version"]
        ):
            raise InvalidNote(f"version: use {row['version']}–{row['current_version']}")
        db.execute(
            """UPDATE page_notes SET resolved_at = coalesce(resolved_at, ?), resolved_by = ?,
               resolved_version = coalesce(?, resolved_version) WHERE id = ?""",
            (_created_at(), by, version, id),
        )
        return _note(_get(db, id))


def reopen(db, id, page_id=None):
    with transaction(db, write=True):
        _owned(db, id, page_id)
        db.execute(
            """UPDATE page_notes SET resolved_at = NULL, resolved_by = NULL,
               resolved_version = NULL WHERE id = ?""",
            (id,),
        )
        return _note(_get(db, id))


def delete(db, id):
    with transaction(db, write=True):
        if not db.execute("DELETE FROM page_notes WHERE id = ?", (id,)).rowcount:
            raise NoteNotFound
