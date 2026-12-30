"""Loopback-only Jellyfin reachability and movie metadata search adapter.

Connects strictly to the validated lexical loopback `NM_JELLYFIN_API_ORIGIN` using
`http.client` directly so environment proxy variables are never consulted and
HTTP 3xx redirects are never followed. Never logs or returns tokens, origins,
or raw response bodies.
"""

from __future__ import annotations

import http.client
import json
from dataclasses import dataclass
from typing import Any

from .config import JellyfinApiOrigin, MediaConfig
from .model import JellyfinReachability

DEFAULT_PROBE_TIMEOUT_SECONDS = 2.0
DEFAULT_SEARCH_TIMEOUT_SECONDS = 5.0
DEFAULT_REFRESH_TIMEOUT_SECONDS = 5.0
_MAX_RESPONSE_BYTES = 64 * 1024
_MAX_SEARCH_RESPONSE_BYTES = 512 * 1024
_PROBE_PATH = "/System/Info"
_MOVIE_REMOTE_SEARCH_PATH = "/Items/RemoteSearch/Movie"
_LIBRARY_REFRESH_PATH = "/Library/Refresh"
_ITEMS_PATH = "/Items"
_MAX_PAGE_RESPONSE_BYTES = 1024 * 1024
MAX_MOVIE_PAGE = 200
_MAX_ITEM_PATH_CHARS = 4096


@dataclass(frozen=True, slots=True)
class JellyfinProbeResult:
    """Bounded reachability result with no origin URL, token, or response payload."""

    state: JellyfinReachability
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class JellyfinMovieMatch:
    """Normalized movie candidate returned by Jellyfin's local metadata search."""

    title: str
    year: int | None
    provider_kind: str | None = None
    provider_id: str | None = None


@dataclass(frozen=True, slots=True)
class JellyfinSearchResult:
    """Bounded metadata search outcome without secrets, origins, or raw bodies."""

    ok: bool
    items: tuple[JellyfinMovieMatch, ...] = ()
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class JellyfinRefreshResult:
    """Bounded library-refresh outcome without secrets, origins, or raw bodies."""

    ok: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class JellyfinMovieItem:
    """Native library movie: 32-hex item id and the server's absolute file path."""

    item_id: str
    path: str


@dataclass(frozen=True, slots=True)
class JellyfinMoviePage:
    """One bounded `/Items` page.

    `total` is `TotalRecordCount` and `raw_count` the number of entries Jellyfin sent
    (before items without a usable path are skipped), so a caller can prove coverage.
    """

    ok: bool
    items: tuple[JellyfinMovieItem, ...] = ()
    total: int | None = None
    raw_count: int = 0
    reason: str | None = None


def _valid_item_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(ch in "0123456789abcdef" for ch in value)
    )


def parse_movie_page(payload: Any, *, limit: int) -> JellyfinMoviePage:
    """Validate a `QueryResult` shape: `{Items: [{Id, Path}], TotalRecordCount}`.

    A malformed envelope, an oversized page, a non-object entry, or an entry without a
    valid 32-hex `Id` fails the whole page closed: such a page cannot prove which item
    owns a path. Entries without a bounded absolute `Path` are skipped (they cannot
    match a library file) but still count toward `raw_count`.
    """
    bad = JellyfinMoviePage(ok=False, reason="jellyfin_bad_response")
    if not isinstance(payload, dict):
        return bad
    raw_items = payload.get("Items")
    total = payload.get("TotalRecordCount")
    if (
        not isinstance(raw_items, list)
        or len(raw_items) > limit
        or type(total) is not int
        or total < 0
    ):
        return bad
    items: list[JellyfinMovieItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict) or not _valid_item_id(entry.get("Id")):
            return bad
        path = entry.get("Path")
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or len(path) > _MAX_ITEM_PATH_CHARS
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
        ):
            continue
        items.append(JellyfinMovieItem(item_id=entry["Id"], path=path))
    return JellyfinMoviePage(
        ok=True, items=tuple(items), total=total, raw_count=len(raw_items)
    )


def _open_connection(
    origin: JellyfinApiOrigin, *, timeout: float
) -> http.client.HTTPConnection:
    if origin.scheme == "https":
        return http.client.HTTPSConnection(origin.host, origin.port, timeout=timeout)
    return http.client.HTTPConnection(origin.host, origin.port, timeout=timeout)


def _clean_bounded_token(value: Any, *, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        return None
    return stripped[:max_len]


def _extract_provider_identity(
    item: dict[str, Any],
) -> tuple[str | None, str | None]:
    raw_ids = item.get("ProviderIds")
    if isinstance(raw_ids, dict):
        normalized_ids: dict[str, str] = {}
        for raw_key, raw_val in raw_ids.items():
            clean_key = _clean_bounded_token(raw_key, max_len=64)
            clean_val = _clean_bounded_token(raw_val, max_len=128)
            if clean_key is not None and clean_val is not None:
                normalized_ids[clean_key.lower()] = clean_val
        for preferred in ("tmdb", "imdb"):
            if preferred in normalized_ids:
                return preferred, normalized_ids[preferred]
        if normalized_ids:
            first_key = min(normalized_ids)
            return first_key, normalized_ids[first_key]

    search_provider = _clean_bounded_token(item.get("SearchProviderName"), max_len=64)
    if search_provider is not None:
        return search_provider.lower(), None
    return "jellyfin", None


def _parse_search_items(payload: Any) -> tuple[JellyfinMovieMatch, ...] | None:
    if not isinstance(payload, list):
        return None
    matches: list[JellyfinMovieMatch] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("Name")
        if not isinstance(raw_name, str):
            continue
        title = raw_name.strip()
        if not title:
            continue
        raw_year = entry.get("ProductionYear")
        year = raw_year if type(raw_year) is int and 1888 <= raw_year <= 9999 else None
        provider_kind, provider_id = _extract_provider_identity(entry)
        matches.append(
            JellyfinMovieMatch(
                title=title,
                year=year,
                provider_kind=provider_kind,
                provider_id=provider_id,
            )
        )
    return tuple(matches)


def _check_config_credentials(
    config: MediaConfig,
) -> tuple[JellyfinApiOrigin | None, str | None, str | None, str | None]:
    """Validate Jellyfin config credentials; returns (origin, key, probe_state, reason)."""
    if config.jellyfin_api_origin is None:
        return None, None, "misconfigured", "jellyfin_api_origin_invalid"
    if config.jellyfin_api_key_state == "missing":
        return None, None, "unconfigured", "jellyfin_api_key_missing"
    if config.jellyfin_api_key_state == "invalid" or config.jellyfin_api_key is None:
        return None, None, "misconfigured", "jellyfin_api_key_invalid"
    return config.jellyfin_api_origin, config.jellyfin_api_key, None, None


class JellyfinClient:
    """Bounded server-to-server client for loopback Jellyfin reachability, search, and refresh."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
        search_timeout: float | None = None,
        refresh_timeout: float | None = None,
    ) -> None:
        self._timeout = timeout
        self._search_timeout = (
            DEFAULT_SEARCH_TIMEOUT_SECONDS
            if search_timeout is None and timeout == DEFAULT_PROBE_TIMEOUT_SECONDS
            else (timeout if search_timeout is None else search_timeout)
        )
        self._refresh_timeout = (
            DEFAULT_REFRESH_TIMEOUT_SECONDS
            if refresh_timeout is None and timeout == DEFAULT_PROBE_TIMEOUT_SECONDS
            else (timeout if refresh_timeout is None else refresh_timeout)
        )

    def probe(self, config: MediaConfig) -> JellyfinProbeResult:
        """Check authenticated loopback Jellyfin reachability without redirects or proxies."""
        origin, api_key, err_state, err_reason = _check_config_credentials(config)
        if origin is None or api_key is None:
            assert err_state is not None
            return JellyfinProbeResult(state=err_state, reason=err_reason)  # type: ignore[arg-type]

        connection = _open_connection(origin, timeout=self._timeout)
        try:
            connection.request(
                "GET",
                _PROBE_PATH,
                headers={
                    "Authorization": f'MediaBrowser Token="{api_key}"',
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            # Drain bounded body bytes without retaining or logging any content.
            response.read(_MAX_RESPONSE_BYTES)
            status = response.status
        except TimeoutError:
            return JellyfinProbeResult(state="unreachable", reason="jellyfin_timeout")
        except OSError, http.client.HTTPException:
            return JellyfinProbeResult(
                state="unreachable", reason="jellyfin_unreachable"
            )
        finally:
            connection.close()

        if status == 200:
            return JellyfinProbeResult(state="reachable", reason=None)
        if status in (401, 403):
            return JellyfinProbeResult(
                state="auth_failed", reason="jellyfin_auth_failed"
            )
        if 300 <= status < 400:
            return JellyfinProbeResult(
                state="unreachable", reason="jellyfin_redirect_rejected"
            )
        return JellyfinProbeResult(state="unreachable", reason="jellyfin_http_error")

    def search_movies(
        self,
        config: MediaConfig,
        *,
        title: str,
        year: int,
    ) -> JellyfinSearchResult:
        """Query Jellyfin's local movie metadata search API without redirects or proxies."""
        origin, api_key, _err_state, err_reason = _check_config_credentials(config)
        if origin is None or api_key is None:
            return JellyfinSearchResult(ok=False, reason=err_reason)

        body = json.dumps(
            {
                "SearchInfo": {"Name": title, "Year": year},
                "IncludeDisabledProviders": False,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        connection = _open_connection(origin, timeout=self._search_timeout)
        try:
            connection.request(
                "POST",
                _MOVIE_REMOTE_SEARCH_PATH,
                body=body,
                headers={
                    "Authorization": f'MediaBrowser Token="{api_key}"',
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            raw_body = response.read(_MAX_SEARCH_RESPONSE_BYTES + 1)
            status = response.status
        except TimeoutError:
            return JellyfinSearchResult(ok=False, reason="jellyfin_timeout")
        except OSError, http.client.HTTPException:
            return JellyfinSearchResult(ok=False, reason="jellyfin_unreachable")
        finally:
            connection.close()

        if status in (401, 403):
            return JellyfinSearchResult(ok=False, reason="jellyfin_auth_failed")
        if 300 <= status < 400:
            return JellyfinSearchResult(ok=False, reason="jellyfin_redirect_rejected")
        if status != 200:
            return JellyfinSearchResult(ok=False, reason="jellyfin_http_error")
        if len(raw_body) > _MAX_SEARCH_RESPONSE_BYTES:
            return JellyfinSearchResult(ok=False, reason="jellyfin_response_too_large")

        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except UnicodeDecodeError, json.JSONDecodeError:
            return JellyfinSearchResult(ok=False, reason="jellyfin_invalid_response")

        items = _parse_search_items(parsed)
        if items is None:
            return JellyfinSearchResult(ok=False, reason="jellyfin_invalid_response")
        return JellyfinSearchResult(ok=True, items=items, reason=None)

    def refresh_library(self, config: MediaConfig) -> JellyfinRefreshResult:
        """Trigger a duplicate-safe loopback Jellyfin library refresh without redirects or proxies."""
        origin, api_key, _err_state, err_reason = _check_config_credentials(config)
        if origin is None or api_key is None:
            return JellyfinRefreshResult(ok=False, reason=err_reason)

        connection = _open_connection(origin, timeout=self._refresh_timeout)
        try:
            connection.request(
                "POST",
                _LIBRARY_REFRESH_PATH,
                body=b"",
                headers={
                    "Authorization": f'MediaBrowser Token="{api_key}"',
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            # Drain bounded response bytes without retaining or logging any content.
            response.read(_MAX_RESPONSE_BYTES)
            status = response.status
        except TimeoutError:
            return JellyfinRefreshResult(ok=False, reason="jellyfin_timeout")
        except OSError, http.client.HTTPException:
            return JellyfinRefreshResult(ok=False, reason="jellyfin_unreachable")
        finally:
            connection.close()

        if status in (200, 202, 204):
            return JellyfinRefreshResult(ok=True, reason=None)
        if status in (401, 403):
            return JellyfinRefreshResult(ok=False, reason="jellyfin_auth_failed")
        if 300 <= status < 400:
            return JellyfinRefreshResult(ok=False, reason="jellyfin_redirect_rejected")
        return JellyfinRefreshResult(ok=False, reason="jellyfin_http_error")

    def movie_page(
        self, config: MediaConfig, *, start_index: int, limit: int = MAX_MOVIE_PAGE
    ) -> JellyfinMoviePage:
        """One stable page of native movies (`SortName`, then `DateCreated`) with `Path`."""
        limit = max(1, min(limit, MAX_MOVIE_PAGE))
        return self._items_query(
            config,
            f"{_ITEMS_PATH}?Recursive=true&IncludeItemTypes=Movie&Fields=Path"
            "&SortBy=SortName,DateCreated,ProductionYear&SortOrder=Ascending"
            f"&StartIndex={int(start_index)}&Limit={limit}"
            "&EnableTotalRecordCount=true&EnableImages=false&EnableUserData=false",
            limit=limit,
        )

    def movies_by_id(
        self, config: MediaConfig, item_ids: tuple[str, ...]
    ) -> JellyfinMoviePage:
        """Current `Path` of up to `MAX_MOVIE_PAGE` known native ids (absent ids are omitted)."""
        if not item_ids or len(item_ids) > MAX_MOVIE_PAGE:
            return JellyfinMoviePage(ok=False, reason="jellyfin_bad_request")
        if not all(_valid_item_id(i) for i in item_ids):
            return JellyfinMoviePage(ok=False, reason="jellyfin_bad_request")
        return self._items_query(
            config,
            f"{_ITEMS_PATH}?Ids={','.join(item_ids)}&Fields=Path"
            "&EnableTotalRecordCount=true&EnableImages=false&EnableUserData=false",
            limit=len(item_ids),
        )

    def _items_query(
        self, config: MediaConfig, query: str, *, limit: int
    ) -> JellyfinMoviePage:
        origin, api_key, _err_state, err_reason = _check_config_credentials(config)
        if origin is None or api_key is None:
            return JellyfinMoviePage(ok=False, reason=err_reason)
        connection = _open_connection(origin, timeout=self._search_timeout)
        try:
            connection.request(
                "GET",
                query,
                headers={
                    "Authorization": f'MediaBrowser Token="{api_key}"',
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            raw_body = response.read(_MAX_PAGE_RESPONSE_BYTES + 1)
            status = response.status
        except TimeoutError:
            return JellyfinMoviePage(ok=False, reason="jellyfin_timeout")
        except OSError, http.client.HTTPException:
            return JellyfinMoviePage(ok=False, reason="jellyfin_unreachable")
        finally:
            connection.close()
        if status in (401, 403):
            return JellyfinMoviePage(ok=False, reason="jellyfin_auth_failed")
        if status != 200 or len(raw_body) > _MAX_PAGE_RESPONSE_BYTES:
            return JellyfinMoviePage(ok=False, reason="jellyfin_http_error")
        try:
            payload = json.loads(raw_body)
        except ValueError, RecursionError:
            return JellyfinMoviePage(ok=False, reason="jellyfin_bad_response")
        return parse_movie_page(payload, limit=limit)


def probe_jellyfin(
    config: MediaConfig, *, timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS
) -> JellyfinProbeResult:
    """Convenience entrypoint for probing Jellyfin reachability."""
    return JellyfinClient(timeout=timeout).probe(config)
