"""Native per-item Jellyfin links for imported media.

`imported` is a disk state; the link is only a convenience. Jellyfin's `/Items` API has
no path filter, so each due import gets one bounded targeted query, and a link is
accepted only on an exact, unique path:

```text
tick: seed cache rows (set-based) ─→ due imports (oldest due first, ≤ LOOKUPS_PER_TICK)
      └─→ per import: /Items?Recursive=true&IncludeItemTypes=Movie&searchTerm=<title>
                      &Fields=Path&Limit=SEARCH_LIMIT
          ├─ exactly one item whose Path == the import's video path → link
          ├─ none, several, or more results than returned            → no link, back off
          └─ transient error                                         → keep, back off
```

A title search that misses only means no link yet; it never yields a wrong link.
Network I/O runs with no lock or transaction held; a result is committed only if the
import still owns the same video path, read again from `candidate_files`. The cache
(`media_links`) holds item id, the media root and video path it was found under, and
freshness only; a link found under another root is never served (a drive move makes the
row due at the next tick), and links are built at read time from the configured private
web URL.
"""

from __future__ import annotations

import logging
import posixpath
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from . import storage
from .config import MediaConfig
from .jellyfin import JellyfinClient, JellyfinMoviePage

logger = logging.getLogger("nm_core.media")

LOOKUPS_PER_TICK = 4
SEARCH_LIMIT = 20
TICK_BUDGET_SECONDS = 2.0
LINK_FRESHNESS = timedelta(hours=24)
MAX_BACKOFF = timedelta(hours=6)


@dataclass(frozen=True, slots=True)
class LinkSummary:
    checked: int = 0
    linked: int = 0
    pending: int = 0
    failed_reason: str | None = None


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _backoff(attempts: int) -> timedelta:
    return min(timedelta(minutes=2 ** min(attempts, 12)), MAX_BACKOFF)


def item_url(web_url: str | None, item_id: str | None) -> str | None:
    """Jellyfin web's item-details route under the configured private web base."""
    if web_url is None or item_id is None:
        return None
    parts = urlsplit(web_url)
    path = parts.path.rstrip("/")
    path = path.removesuffix("/index.html")
    if not path.endswith("/web"):
        path = f"{path}/web"
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            f"{path}/",
            "",
            f"/details?id={quote(item_id, safe='')}",
        )
    )


# --- cache rows ------------------------------------------------------------------

_VIDEOS = """
SELECT i.id AS import_id, min(f.current_relpath) AS relpath
FROM imports i
JOIN candidate_files f ON f.candidate_id = i.candidate_id AND f.kind = 'video'
GROUP BY i.id HAVING count(*) = 1
"""


def _seed_needed(db, root: str) -> bool:
    return bool(
        db.execute(
            f"WITH v AS ({_VIDEOS}) SELECT EXISTS (SELECT 1 FROM v"
            " LEFT JOIN media_links l ON l.import_id = v.import_id"
            " WHERE l.import_id IS NULL OR l.video_relpath != v.relpath"
            " OR l.media_root != ?)",
            (root,),
        ).fetchone()[0]
    )


def _seed_rows(db, now: str, root: str) -> None:
    """One row per import; a changed video path or media root (a drive move)
    invalidates the cached item at once and makes the row due."""
    db.execute(
        f"WITH v AS ({_VIDEOS})"
        " INSERT INTO media_links (import_id, media_root, video_relpath, next_check_at)"
        " SELECT import_id, ?, relpath, ? FROM v WHERE true"
        " ON CONFLICT (import_id) DO UPDATE SET media_root = excluded.media_root,"
        " video_relpath = excluded.video_relpath,"
        " item_id = NULL, attempts = 0, next_check_at = excluded.next_check_at"
        " WHERE media_links.video_relpath != excluded.video_relpath"
        " OR media_links.media_root != excluded.media_root",
        (root, now),
    )


def _seed(database: Path | None, now: str, root: str) -> None:
    with storage._tx(database) as db:
        if not _seed_needed(db, root):
            return
    with storage._tx(database, write=True) as db:
        _seed_rows(db, now, root)


def _current_paths(db, import_ids: list[str]) -> dict[str, str]:
    """The single video path each import owns right now (absent when not exactly one)."""
    marks = ", ".join("?" for _ in import_ids)
    return {
        r["import_id"]: r["relpath"]
        for r in db.execute(
            f"SELECT i.id AS import_id, min(f.current_relpath) AS relpath"
            f" FROM imports i JOIN candidate_files f ON f.candidate_id = i.candidate_id"
            f" AND f.kind = 'video' WHERE i.id IN ({marks})"
            f" GROUP BY i.id HAVING count(*) = 1",
            import_ids,
        ).fetchall()
    }


# --- lookup -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Due:
    import_id: str
    relpath: str
    title: str
    attempts: int


# Imports whose candidate has an unfinished removal: their links are left alone.
_HELD = "SELECT i.id FROM imports i JOIN media_removals r ON r.candidate_id = i.candidate_id"


def _due(database: Path | None, now_iso: str) -> list[_Due]:
    with storage._tx(database) as db:
        rows = db.execute(
            "SELECT l.import_id, l.video_relpath, l.attempts, i.title FROM media_links l"
            " JOIN imports i ON i.id = l.import_id WHERE l.next_check_at <= ?"
            f" AND l.import_id NOT IN ({_HELD})"
            " ORDER BY l.next_check_at ASC, l.import_id ASC LIMIT ?",
            (now_iso, LOOKUPS_PER_TICK),
        ).fetchall()
    return [
        _Due(r["import_id"], r["video_relpath"], r["title"], r["attempts"])
        for r in rows
    ]


def _unique_exact(page: JellyfinMoviePage, path: str) -> tuple[bool, str | None]:
    """(conclusive, item): exactly one returned entry whose path equals `path`.

    A reply that holds fewer entries than its total is not conclusive: a second exact
    match could be among the results it left out.
    """
    if not page.ok or page.total is None:
        return False, None
    if page.total > page.raw_count:
        return True, None
    ids = [item.item_id for item in page.items]
    if len(set(ids)) != len(ids):
        return True, None  # one id returned twice: a malformed reply, never a link
    hits = [item.item_id for item in page.items if item.path == path]
    return True, (hits[0] if len(hits) == 1 else None)


def _commit(
    database: Path | None,
    due: _Due,
    root: str,
    item: str | None,
    now: datetime,
    *,
    keep: bool,
) -> bool:
    """Write one outcome if the import still owns the looked-up path under the looked-up
    root; True if linked."""
    now_iso = _iso(now)
    with storage._tx(database, write=True) as db:
        current = _current_paths(db, [due.import_id]).get(due.import_id)
        cached = db.execute(
            "SELECT media_root, video_relpath FROM media_links WHERE import_id = ?",
            (due.import_id,),
        ).fetchone()
        if (
            current != due.relpath
            or cached is None
            or tuple(cached)
            != (
                root,
                due.relpath,
            )
        ):
            return False  # moved during the lookup: the next seed resets the row
        if db.execute(f"{_HELD} AND i.id = ?", (due.import_id,)).fetchone():
            return False  # a removal started during the lookup
        if item is not None:
            db.execute(
                "UPDATE media_links SET item_id = ?, attempts = 0, checked_at = ?,"
                " next_check_at = ? WHERE import_id = ?",
                (item, now_iso, _iso(now + LINK_FRESHNESS), due.import_id),
            )
            return True
        db.execute(
            "UPDATE media_links SET item_id = CASE WHEN ? THEN item_id END,"
            " attempts = ?, checked_at = ?, next_check_at = ? WHERE import_id = ?",
            (
                keep,
                due.attempts + 1,
                now_iso,
                _iso(now + _backoff(due.attempts)),
                due.import_id,
            ),
        )
        return False


def refresh_links(
    cfg: MediaConfig,
    client: JellyfinClient,
    *,
    database: Path | None = None,
    now: datetime | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> LinkSummary:
    """One bounded tick: at most `LOOKUPS_PER_TICK` queries within the time budget."""
    if cfg.root is None or cfg.jellyfin_api_key_state != "configured":
        return LinkSummary(failed_reason="jellyfin_unconfigured")
    now = datetime.now(UTC) if now is None else now
    root = str(cfg.root)
    _seed(database, _iso(now), root)
    deadline = clock() + TICK_BUDGET_SECONDS
    checked = linked = pending = 0
    reason: str | None = None
    for due in _due(database, _iso(now)):
        if clock() >= deadline:
            break
        page = client.find_movies(cfg, search_term=due.title, limit=SEARCH_LIMIT)
        checked += 1
        conclusive, item = _unique_exact(page, posixpath.join(root, due.relpath))
        if not conclusive:
            reason = page.reason or "jellyfin_error"
        if _commit(database, due, root, item, now, keep=not conclusive):
            linked += 1
        else:
            pending += 1
    if reason is not None:
        logger.info("media: link_lookup_incomplete reason=%s", reason)
    return LinkSummary(
        checked=checked, linked=linked, pending=pending, failed_reason=reason
    )
