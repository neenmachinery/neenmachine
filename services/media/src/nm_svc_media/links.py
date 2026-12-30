"""Native per-item Jellyfin links for imported media.

`imported` is a disk state; the link is only a convenience. One bounded job per
scheduler tick (outside the reconcile lock) checks the imports that are due, oldest
due first: it reads the native movie list in stable pages, matches the exact absolute
video path, and commits a link only when one native item has that path and the import
still owns the same path. The import-scoped cache (`media_links`) holds item id and
freshness only; links are built at read time from the configured private web URL.

Jellyfin's `/Items` API has no path filter, so the sweep pages the whole movie list
(`SortName`, `DateCreated`, `ProductionYear`; no unique sort key exists) and discards a
sweep whose `TotalRecordCount` changes or that repeats an item id. Nothing about a sweep
is persisted; an incomplete sweep retries on a later tick.
"""

from __future__ import annotations

import logging
import posixpath
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from . import storage
from .config import MediaConfig
from .jellyfin import MAX_MOVIE_PAGE, JellyfinClient

logger = logging.getLogger("nm_core.media")

MAX_DUE_PER_TICK = 50
MAX_PAGES_PER_SWEEP = 25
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


def _sync_rows(db, now: str) -> None:
    """One row per import; a changed video path invalidates the cached item at once."""
    rows = db.execute(
        """
        SELECT i.id AS import_id, f.current_relpath AS relpath
        FROM imports i
        JOIN candidate_files f ON f.candidate_id = i.candidate_id AND f.kind = 'video'
        """
    ).fetchall()
    by_import: dict[str, list[str]] = {}
    for r in rows:
        by_import.setdefault(r["import_id"], []).append(r["relpath"])
    for import_id, paths in by_import.items():
        if len(paths) != 1:
            continue
        relpath = paths[0]
        cur = db.execute(
            "SELECT video_relpath FROM media_links WHERE import_id = ?", (import_id,)
        ).fetchone()
        if cur is None:
            db.execute(
                "INSERT INTO media_links (import_id, video_relpath, next_check_at)"
                " VALUES (?, ?, ?)",
                (import_id, relpath, now),
            )
        elif cur["video_relpath"] != relpath:
            db.execute(
                "UPDATE media_links SET video_relpath = ?, item_id = NULL, attempts = 0,"
                " next_check_at = ? WHERE import_id = ?",
                (relpath, now, import_id),
            )


def _sweep(
    cfg: MediaConfig, client: JellyfinClient, wanted: set[str]
) -> tuple[dict[str, set[str]] | None, str | None]:
    """Collect native ids per wanted absolute path over one complete consistent sweep."""
    found: dict[str, set[str]] = {}
    seen: set[str] = set()
    total: int | None = None
    start = 0
    for _ in range(MAX_PAGES_PER_SWEEP):
        page = client.movie_page(cfg, start_index=start, limit=MAX_MOVIE_PAGE)
        if not page.ok:
            return None, page.reason or "jellyfin_error"
        if total is None:
            total = page.total
        elif page.total != total:
            return None, "index_changed"
        for item in page.items:
            if item.item_id in seen:
                return None, "index_changed"
            seen.add(item.item_id)
            if item.path in wanted:
                found.setdefault(item.path, set()).add(item.item_id)
        start += MAX_MOVIE_PAGE
        if total is None or start >= total or not page.items:
            return found, None
    return None, "library_too_large"


def refresh_links(
    cfg: MediaConfig,
    client: JellyfinClient,
    *,
    database: Path | None = None,
    now: datetime | None = None,
) -> LinkSummary:
    """One bounded, fair lookup tick. Network I/O runs with no lock or transaction held."""
    if cfg.root is None or cfg.jellyfin_api_key_state != "configured":
        return LinkSummary(failed_reason="jellyfin_unconfigured")
    now_dt = datetime.now(UTC) if now is None else now
    now_iso = _iso(now_dt)
    with storage._tx(database, write=True) as db:
        _sync_rows(db, now_iso)
        due = db.execute(
            "SELECT import_id, video_relpath, attempts FROM media_links"
            " WHERE next_check_at <= ? AND import_id NOT IN ("
            "SELECT i.id FROM imports i JOIN media_removals r"
            " ON r.candidate_id = i.candidate_id)"
            " ORDER BY next_check_at ASC, import_id ASC LIMIT ?",
            (now_iso, MAX_DUE_PER_TICK),
        ).fetchall()
    if not due:
        return LinkSummary()
    root = str(cfg.root)
    expected = {r["import_id"]: (r["video_relpath"], r["attempts"]) for r in due}
    wanted = {posixpath.join(root, rel) for rel, _a in expected.values()}

    found, reason = _sweep(cfg, client, wanted)

    linked = pending = 0
    with storage._tx(database, write=True) as db:
        for import_id, (relpath, attempts) in expected.items():
            ids = (
                None
                if found is None
                else found.get(posixpath.join(root, relpath), set())
            )
            # Recheck after the network: the import must still own the same video path.
            row = db.execute(
                "SELECT video_relpath FROM media_links WHERE import_id = ?",
                (import_id,),
            ).fetchone()
            if row is None or row["video_relpath"] != relpath:
                continue
            if ids is not None and len(ids) == 1:
                db.execute(
                    "UPDATE media_links SET item_id = ?, attempts = 0, checked_at = ?,"
                    " next_check_at = ? WHERE import_id = ?",
                    (
                        next(iter(ids)),
                        now_iso,
                        _iso(now_dt + LINK_FRESHNESS),
                        import_id,
                    ),
                )
                linked += 1
                continue
            # Absent or ambiguous after a complete sweep clears the link; a failed
            # sweep keeps the last verified link and retries later.
            if ids is not None:
                db.execute(
                    "UPDATE media_links SET item_id = NULL WHERE import_id = ?",
                    (import_id,),
                )
            db.execute(
                "UPDATE media_links SET attempts = ?, checked_at = ?, next_check_at = ?"
                " WHERE import_id = ?",
                (attempts + 1, now_iso, _iso(now_dt + _backoff(attempts)), import_id),
            )
            pending += 1
    if reason is not None:
        logger.info("media: link_sweep_incomplete reason=%s", reason)
    return LinkSummary(
        checked=len(expected), linked=linked, pending=pending, failed_reason=reason
    )
