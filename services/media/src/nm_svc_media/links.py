"""Native per-item Jellyfin links for imported media.

`imported` is a disk state; the link is only a convenience. Jellyfin's `/Items` API
has no path filter, so links come from one sweep of the native movie list that is
resumed across scheduler ticks:

```text
tick: seed cache rows (set-based) ─→ no sweep? take due imports (oldest due first)
      └─→ read ≤ PAGES_PER_TICK pages within TICK_BUDGET_SECONDS ─→ more pages? stop
          └─→ complete: re-read hit and cached ids ─→ recheck import paths ─→ commit
```

Each page must cover exactly its slice of `TotalRecordCount`; a changed total, a short
or empty middle page, or a repeated id discards the sweep (it restarts later). Nothing
is published or cleared from an incomplete sweep. A transient fetch error keeps the
pages already read and retries with backoff. Bookkeeping is bounded by the local
targets (at most `MAX_SWEEP_IMPORTS` paths and their matches), not by library size.

Network I/O runs with no lock or transaction held; results are committed only if the
import still owns the same video path, read again from `candidate_files`. The cache
(`media_links`) holds item id and freshness only; links are built at read time from
the configured private web URL. Sweep state lives in memory: a restart starts over.
"""

from __future__ import annotations

import logging
import posixpath
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from . import storage
from .config import MediaConfig
from .jellyfin import MAX_MOVIE_PAGE, JellyfinClient

logger = logging.getLogger("nm_core.media")

PAGE_SIZE = 100
PAGES_PER_TICK = 2
TICK_BUDGET_SECONDS = 2.0
MAX_SWEEP_IMPORTS = 200
LINK_FRESHNESS = timedelta(hours=24)
MAX_BACKOFF = timedelta(hours=6)
MAX_FETCH_RETRY_SECONDS = 600.0


@dataclass(frozen=True, slots=True)
class LinkSummary:
    checked: int = 0
    linked: int = 0
    pending: int = 0
    pages: int = 0
    complete: bool = False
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

_HELD = "SELECT i.id FROM imports i JOIN media_removals r ON r.candidate_id = i.candidate_id"


def _seed_needed(db) -> bool:
    return bool(
        db.execute(
            f"WITH v AS ({_VIDEOS}) SELECT EXISTS (SELECT 1 FROM v"
            " LEFT JOIN media_links l ON l.import_id = v.import_id"
            " WHERE l.import_id IS NULL OR l.video_relpath != v.relpath)"
        ).fetchone()[0]
    )


def _seed_rows(db, now: str) -> None:
    """One row per import; a changed video path invalidates the cached item at once."""
    db.execute(
        f"WITH v AS ({_VIDEOS})"
        " INSERT INTO media_links (import_id, video_relpath, next_check_at)"
        " SELECT import_id, relpath, ? FROM v WHERE true"
        " ON CONFLICT (import_id) DO UPDATE SET video_relpath = excluded.video_relpath,"
        " item_id = NULL, attempts = 0, next_check_at = excluded.next_check_at"
        " WHERE media_links.video_relpath != excluded.video_relpath",
        (now,),
    )


def _seed(database: Path | None, now: str) -> None:
    with storage._tx(database) as db:
        if not _seed_needed(db):
            return
    with storage._tx(database, write=True) as db:
        _seed_rows(db, now)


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


# --- sweep ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Target:
    relpath: str
    attempts: int
    cached_item: str | None


@dataclass(slots=True)
class _Sweep:
    key: tuple[str, str]
    targets: dict[str, _Target]
    wanted: frozenset[str]
    total: int | None = None
    start: int = 0
    last_id: str | None = None
    found: dict[str, set[str]] = field(default_factory=dict)
    verified: dict[str, str] | None = None
    failures: int = 0
    retry_at: float = 0.0


class LinkScanner:
    """One in-memory sweep, resumed across ticks (the scheduler thread is the only caller)."""

    def __init__(
        self,
        *,
        page_size: int = PAGE_SIZE,
        pages_per_tick: int = PAGES_PER_TICK,
        tick_budget: float = TICK_BUDGET_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._page_size = max(1, min(page_size, MAX_MOVIE_PAGE))
        self._pages_per_tick = pages_per_tick
        self._budget = tick_budget
        self._clock = clock
        self._sweep: _Sweep | None = None

    def tick(
        self,
        cfg: MediaConfig,
        client: JellyfinClient,
        *,
        database: Path | None,
        now: datetime,
    ) -> LinkSummary:
        now_iso = _iso(now)
        _seed(database, now_iso)
        assert cfg.root is not None
        key = (str(cfg.root), str(cfg.jellyfin_api_origin))
        sweep = self._sweep
        if sweep is not None and sweep.key != key:
            sweep = self._sweep = None
        if sweep is None:
            sweep = self._start(key, str(cfg.root), database, now_iso)
            if sweep is None:
                return LinkSummary()
            self._sweep = sweep
        if self._clock() < sweep.retry_at:
            return LinkSummary(failed_reason="retry_wait")
        pages, reason = self._read_pages(cfg, client, sweep)
        if reason is None and sweep.verified is None and self._pages_done(sweep):
            reason = self._verify(cfg, client, sweep)
        if reason is not None:
            if reason in ("index_changed", "page_coverage"):
                self._sweep = None
            else:
                sweep.failures += 1
                sweep.retry_at = self._clock() + min(
                    30.0 * 2 ** min(sweep.failures, 10), MAX_FETCH_RETRY_SECONDS
                )
            logger.info("media: link_sweep_incomplete reason=%s", reason)
            return LinkSummary(pages=pages, failed_reason=reason)
        if sweep.verified is None:
            return LinkSummary(pages=pages)
        self._sweep = None
        return self._apply(sweep, str(cfg.root), database, now, pages)

    def _start(
        self, key: tuple[str, str], root: str, database: Path | None, now_iso: str
    ) -> _Sweep | None:
        with storage._tx(database) as db:
            due = db.execute(
                "SELECT import_id, video_relpath, attempts, item_id FROM media_links"
                f" WHERE next_check_at <= ? AND import_id NOT IN ({_HELD})"
                " ORDER BY next_check_at ASC, import_id ASC"
                " LIMIT ?",
                (now_iso, MAX_SWEEP_IMPORTS),
            ).fetchall()
        if not due:
            return None
        targets = {
            r["import_id"]: _Target(r["video_relpath"], r["attempts"], r["item_id"])
            for r in due
        }
        wanted = frozenset(posixpath.join(root, t.relpath) for t in targets.values())
        return _Sweep(key=key, targets=targets, wanted=wanted)

    def _pages_done(self, sweep: _Sweep) -> bool:
        return sweep.total is not None and sweep.start >= sweep.total

    def _read_pages(
        self, cfg: MediaConfig, client: JellyfinClient, sweep: _Sweep
    ) -> tuple[int, str | None]:
        deadline = self._clock() + self._budget
        pages = 0
        while (
            not self._pages_done(sweep)
            and pages < self._pages_per_tick
            and self._clock() < deadline
        ):
            page = client.movie_page(
                cfg, start_index=sweep.start, limit=self._page_size
            )
            pages += 1
            if not page.ok or page.total is None:
                return pages, page.reason or "jellyfin_error"
            if sweep.total is None:
                sweep.total = page.total
            elif page.total != sweep.total:
                return pages, "index_changed"
            # Raw coverage: every page holds exactly its slice of the total.
            if page.raw_count != min(self._page_size, sweep.total - sweep.start):
                return pages, "page_coverage"
            ids = [item.item_id for item in page.items]
            if len(set(ids)) != len(ids) or (ids and ids[0] == sweep.last_id):
                return pages, "index_changed"
            for item in page.items:
                if item.path not in sweep.wanted:
                    continue
                hits = sweep.found.setdefault(item.path, set())
                if any(item.item_id in s for s in sweep.found.values()):
                    return pages, "index_changed"
                hits.add(item.item_id)
            if ids:
                sweep.last_id = ids[-1]
            sweep.start += page.raw_count
        return pages, None

    def _verify(
        self, cfg: MediaConfig, client: JellyfinClient, sweep: _Sweep
    ) -> str | None:
        """Re-read every hit and every cached id by native id before anything commits."""
        ids = sorted(
            {i for hits in sweep.found.values() for i in hits}
            | {t.cached_item for t in sweep.targets.values() if t.cached_item}
        )
        verified: dict[str, str] = {}
        for at in range(0, len(ids), MAX_MOVIE_PAGE):
            batch = tuple(ids[at : at + MAX_MOVIE_PAGE])
            page = client.movies_by_id(cfg, batch)
            if not page.ok:
                return page.reason or "jellyfin_error"
            if page.raw_count > len(batch):
                return "page_coverage"
            for item in page.items:
                if item.item_id in batch:
                    verified[item.item_id] = item.path
        sweep.verified = verified
        return None

    def _apply(
        self,
        sweep: _Sweep,
        root: str,
        database: Path | None,
        now: datetime,
        pages: int,
    ) -> LinkSummary:
        assert sweep.verified is not None
        now_iso = _iso(now)
        linked = pending = 0
        with storage._tx(database, write=True) as db:
            current = _current_paths(db, list(sweep.targets))
            # A removal that started mid-sweep holds its import: leave its link alone.
            held = {r[0] for r in db.execute(_HELD)}
            cached = {
                r["import_id"]: r["video_relpath"]
                for r in db.execute(
                    "SELECT import_id, video_relpath FROM media_links WHERE import_id IN"
                    f" ({', '.join('?' for _ in sweep.targets)})",
                    list(sweep.targets),
                ).fetchall()
            }
            for import_id, target in sweep.targets.items():
                # The import must still own the same video path, read again now.
                if (
                    import_id in held
                    or current.get(import_id) != target.relpath
                    or cached.get(import_id) != target.relpath
                ):
                    continue
                path = posixpath.join(root, target.relpath)
                hits = sweep.found.get(path, set())
                item = None
                if len(hits) == 1:
                    (only,) = hits
                    if sweep.verified.get(only) == path:
                        item = only
                elif (
                    not hits
                    and target.cached_item is not None
                    and sweep.verified.get(target.cached_item) == path
                ):
                    item = target.cached_item  # still there by id: the sweep missed it
                if item is not None:
                    db.execute(
                        "UPDATE media_links SET item_id = ?, attempts = 0,"
                        " checked_at = ?, next_check_at = ? WHERE import_id = ?",
                        (item, now_iso, _iso(now + LINK_FRESHNESS), import_id),
                    )
                    linked += 1
                    continue
                # Absent or ambiguous after a complete, verified sweep: no link.
                db.execute(
                    "UPDATE media_links SET item_id = NULL, attempts = ?, checked_at = ?,"
                    " next_check_at = ? WHERE import_id = ?",
                    (
                        target.attempts + 1,
                        now_iso,
                        _iso(now + _backoff(target.attempts)),
                        import_id,
                    ),
                )
                pending += 1
        return LinkSummary(
            checked=len(sweep.targets),
            linked=linked,
            pending=pending,
            pages=pages,
            complete=True,
        )


_SCANNER = LinkScanner()


def refresh_links(
    cfg: MediaConfig,
    client: JellyfinClient,
    *,
    database: Path | None = None,
    now: datetime | None = None,
    scanner: LinkScanner | None = None,
) -> LinkSummary:
    """One bounded lookup tick. Network I/O runs with no lock or transaction held."""
    if cfg.root is None or cfg.jellyfin_api_key_state != "configured":
        return LinkSummary(failed_reason="jellyfin_unconfigured")
    return (scanner or _SCANNER).tick(
        cfg,
        client,
        database=database,
        now=datetime.now(UTC) if now is None else now,
    )
