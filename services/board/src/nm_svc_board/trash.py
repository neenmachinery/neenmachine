"""Board trash: move, list, restore, and purge; storage._board hides trashed boards."""

from datetime import UTC, datetime, timedelta

from . import storage
from .model import BoardError

TRASH_DAYS = 30


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _entry(row) -> dict:
    deleted = datetime.fromisoformat(row["deleted_at"])
    return {
        "id": row["id"],
        "title": row["title"],
        "deleted_at": row["deleted_at"],
        "purge_at": _stamp(deleted + timedelta(days=TRASH_DAYS)),
    }


def _trashed(db, board_id: str):
    row = db.execute(
        "SELECT id,title,revision,deleted_at FROM boards WHERE id=? AND deleted_at IS NOT NULL",
        (board_id,),
    ).fetchone()
    if row is None:
        raise BoardError(404, "not_in_trash", f"board {board_id} is not in trash.")
    return row


def trash(board_id: str) -> dict:
    """Hide the board; its revision, elements, and history stay unchanged."""
    with storage._transaction(write=True) as db:
        board = storage._board(db, board_id)
        now = storage._now()
        storage._prepare_activity_event(
            kind="board_trashed",
            object_id=board["id"],
            occurred_at=now,
            author=None,
            object_title=board["title"],
            revision=board["revision"],
        )
        db.execute("UPDATE boards SET deleted_at=? WHERE id=?", (now, board_id))
        storage.append_activity_event(
            db,
            kind="board_trashed",
            object_id=board["id"],
            occurred_at=now,
            author=None,
            object_title=board["title"],
            revision=board["revision"],
        )
        return _entry(_trashed(db, board_id))


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def entries(q: str, limit: int, offset: int) -> dict:
    where, params = "deleted_at IS NOT NULL", []
    if q:
        where += " AND title LIKE ? ESCAPE '\\'"
        params.append(_like(q))
    with storage._transaction() as db:
        total = db.execute(
            f"SELECT count(*) FROM boards WHERE {where}", params
        ).fetchone()[0]
        rows = db.execute(
            f"SELECT id,title,deleted_at FROM boards WHERE {where} "
            "ORDER BY deleted_at DESC,id LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return {
        "items": [_entry(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def restore(board_id: str) -> dict:
    with storage._transaction(write=True) as db:
        trashed_row = _trashed(db, board_id)
        now = storage._now()
        storage._prepare_activity_event(
            kind="board_restored",
            object_id=trashed_row["id"],
            occurred_at=now,
            author=None,
            object_title=trashed_row["title"],
            revision=trashed_row["revision"],
        )
        db.execute("UPDATE boards SET deleted_at=NULL WHERE id=?", (board_id,))
        board = storage._board(db, board_id)
        storage.append_activity_event(
            db,
            kind="board_restored",
            object_id=trashed_row["id"],
            occurred_at=now,
            author=None,
            object_title=trashed_row["title"],
            revision=trashed_row["revision"],
        )
    return {key: board[key] for key in ("id", "title", "revision", "updated_at")}


def purge(board_id: str) -> None:
    """Delete one trashed board; the foreign keys cascade its elements and history."""
    with storage._transaction(write=True) as db:
        _trashed(db, board_id)
        db.execute("DELETE FROM boards WHERE id=?", (board_id,))


def purge_expired(now: datetime | None = None) -> int:
    """Scheduler target: delete boards trashed more than TRASH_DAYS ago."""
    cutoff = _stamp((now or datetime.now(UTC)) - timedelta(days=TRASH_DAYS))
    with storage._transaction(write=True) as db:
        return db.execute(
            "DELETE FROM boards WHERE deleted_at IS NOT NULL AND deleted_at < ?",
            (cutoff,),
        ).rowcount
