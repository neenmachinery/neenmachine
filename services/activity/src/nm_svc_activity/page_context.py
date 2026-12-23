"""Read one bounded Artifacts page snapshot for an Activity event."""

import re

from nm_core.detail_limits import DetailDeadline
from nm_core.manifest import LOOPBACK, load_manifest

from . import detail_http
from .model import PAGE_KINDS
from .neenmachine import (
    _ARTIFACTS_MANIFEST,
    MAX_INT32,
    MAX_INT64,
    has_disallowed_unicode,
    page_event_extra,
    parse_json_bytes,
    utf8_bytes,
    validate_bounded_text,
    validate_hex32,
    validate_iso_timestamp,
    validate_page_event,
)

_MAX_CONTEXT_BYTES = 256 * 1024
_MAX_URL_BYTES = 2048
_MAX_TAGS = 12
_MAX_DURATION_SEC = 24 * 60 * 60
_MAX_READING_TIME_MIN = 600
_MAX_SERIES_POSITION = 999
_SEQ_RE = re.compile(r"page_event:([1-9][0-9]{0,18})", re.ASCII)
_HTTP_URL_RE = re.compile(r"https?://\S+")
_TAG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}", re.ASCII)
_SERIES_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
_CONTEXT_KEYS = frozenset({"type", "event", "page", "change"})
_PAGE_SUMMARY_KEYS = frozenset(
    {
        "id",
        "title",
        "subtitle",
        "kind",
        "cover_url",
        "tags",
        "duration_sec",
        "reading_time_min",
        "author",
        "series",
        "version",
        "updated_at",
        "url",
    }
)
_PAGE_SUMMARY_KINDS = frozenset(
    {"video", "lesson", "explainer", "interactive", "report"}
)
_SERIES_KEYS = frozenset({"slug", "title", "position"})


class PageEventMissing(Exception):
    pass


async def _read_context(url: str, deadline: DetailDeadline) -> tuple[int, bytearray]:
    async with detail_http.client() as conn:
        return await detail_http.read_page(
            conn,
            "GET",
            url,
            deadline=deadline,
            request_seconds=5,
            byte_limit=_MAX_CONTEXT_BYTES,
        )


def _validate_page_url(value: object, page_id: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= _MAX_URL_BYTES
        or has_disallowed_unicode(value)
        or not _HTTP_URL_RE.fullmatch(value)
        or len(utf8_bytes(value)) > _MAX_URL_BYTES
        or not value.endswith(f"/p/{page_id}/")
    ):
        raise ValueError("invalid page url")
    return value


def _validate_cover_url(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or has_disallowed_unicode(value)
        or any(char.isspace() for char in value)
        or len(utf8_bytes(value)) > _MAX_URL_BYTES
    ):
        raise ValueError("invalid page cover_url")
    if not (
        (value.startswith("/") and not value.startswith("//"))
        or _HTTP_URL_RE.fullmatch(value)
    ):
        raise ValueError("invalid page cover_url")
    return value


def _validate_series(value: object) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != _SERIES_KEYS:
        raise ValueError("invalid page series")
    slug, position = value["slug"], value["position"]
    if not isinstance(slug, str) or not _SERIES_SLUG_RE.fullmatch(slug):
        raise ValueError("invalid page series slug")
    title = validate_bounded_text(value["title"], max_chars=200)
    if type(position) is not int or not 1 <= position <= _MAX_SERIES_POSITION:
        raise ValueError("invalid page series position")
    return {"slug": slug, "title": title, "position": position}


def _validate_page_summary(page: object, expected_id: str) -> dict:
    if not isinstance(page, dict) or set(page) != _PAGE_SUMMARY_KEYS:
        raise ValueError("invalid page summary")
    page_id = validate_hex32(page["id"])
    if page_id != expected_id:
        raise ValueError("page summary id mismatch")
    title = validate_bounded_text(page["title"], max_chars=200)
    subtitle = (
        None
        if page["subtitle"] is None
        else validate_bounded_text(page["subtitle"], max_chars=300)
    )
    kind = page["kind"]
    if kind is not None and (
        not isinstance(kind, str) or kind not in _PAGE_SUMMARY_KINDS
    ):
        raise ValueError("invalid page kind")
    cover_url = _validate_cover_url(page["cover_url"])
    tags = page["tags"]
    if (
        not isinstance(tags, list)
        or len(tags) > _MAX_TAGS
        or not all(isinstance(tag, str) and _TAG_RE.fullmatch(tag) for tag in tags)
        or len(set(tags)) != len(tags)
    ):
        raise ValueError("invalid page tags")
    duration_sec = page["duration_sec"]
    if duration_sec is not None and (
        type(duration_sec) is not int or not 0 <= duration_sec <= _MAX_DURATION_SEC
    ):
        raise ValueError("invalid page duration_sec")
    reading_time_min = page["reading_time_min"]
    if reading_time_min is not None and (
        type(reading_time_min) is not int
        or not 0 <= reading_time_min <= _MAX_READING_TIME_MIN
    ):
        raise ValueError("invalid page reading_time_min")
    author = (
        None
        if page["author"] is None
        else validate_bounded_text(page["author"], max_chars=100)
    )
    series = _validate_series(page["series"])
    version = page["version"]
    if type(version) is not int or not 1 <= version <= MAX_INT32:
        raise ValueError("invalid page version")
    updated_at = validate_iso_timestamp(page["updated_at"], max_chars=40)
    url = _validate_page_url(page["url"], page_id)
    return {
        "id": page_id,
        "title": title,
        "subtitle": subtitle,
        "kind": kind,
        "cover_url": cover_url,
        "tags": list(tags),
        "duration_sec": duration_sec,
        "reading_time_min": reading_time_min,
        "author": author,
        "series": series,
        "version": version,
        "updated_at": updated_at,
        "url": url,
    }


def _validate_change(change: object, producer_event: dict, *, revoked: bool) -> dict:
    if not isinstance(change, dict):
        raise TypeError("invalid page change")
    kind, meta = producer_event["kind"], producer_event["metadata"]
    if kind in ("page_published", "page_updated"):
        expected_type = "published" if kind == "page_published" else "updated"
        if (
            set(change) != {"type", "version", "object_title"}
            or change["type"] != expected_type
            or type(change["version"]) is not int
            or change["version"] != meta["version"]
            or not isinstance(change["object_title"], str)
            or change["object_title"] != meta["object_title"]
        ):
            raise ValueError("invalid page change")
        return {
            "type": expected_type,
            "version": change["version"],
            "object_title": change["object_title"],
        }
    if kind == "page_restored":
        if (
            set(change) != {"type", "version", "restored_from", "object_title"}
            or change["type"] != "restored"
            or type(change["version"]) is not int
            or change["version"] != meta["version"]
            or type(change["restored_from"]) is not int
            or change["restored_from"] != meta["restored_from"]
            or not isinstance(change["object_title"], str)
            or change["object_title"] != meta["object_title"]
        ):
            raise ValueError("invalid page restore change")
        return {
            "type": "restored",
            "version": change["version"],
            "restored_from": change["restored_from"],
            "object_title": change["object_title"],
        }
    # page_noted
    if (
        set(change)
        != {"type", "version", "object_title", "note_id", "body", "live", "resolved"}
        or change["type"] != "noted"
        or type(change["version"]) is not int
        or change["version"] != meta["version"]
        or not isinstance(change["object_title"], str)
        or change["object_title"] != meta["object_title"]
        or type(change["note_id"]) is not int
        or change["note_id"] != meta["note_id"]
        or not isinstance(change["body"], str)
        or change["body"] != meta["body"]
        or type(change["live"]) is not bool
    ):
        raise ValueError("invalid page note change")
    live, resolved = change["live"], change["resolved"]
    if revoked and live:
        raise ValueError("revoked page note cannot be live")
    if live:
        if type(resolved) is not bool:
            raise ValueError("live page note requires boolean resolved")
    elif resolved is not None:
        raise ValueError("deleted page note requires null resolved")
    return {
        "type": "noted",
        "version": change["version"],
        "object_title": change["object_title"],
        "note_id": change["note_id"],
        "body": change["body"],
        "live": live,
        "resolved": resolved,
    }


def _check_event_match(event: dict, producer_event: dict, seq: int) -> None:
    author = producer_event["author"]
    expected_actor = author["name"] if author is not None else None
    if (
        producer_event["id"] != seq
        or producer_event["kind"] != event["kind"]
        or producer_event["event_title"] != event["title"]
        or producer_event["occurred_at"] != event["occurred_at"]
        or expected_actor != event["actor"]
    ):
        raise ValueError("page context event mismatch")
    extra = event.get("extra")
    if extra and extra != page_event_extra(producer_event):
        raise ValueError("page context extra mismatch")


def resolve(event: dict, *, deadline: DetailDeadline) -> dict:
    if event.get("kind") not in PAGE_KINDS:
        raise ValueError("invalid page event kind")
    match = _SEQ_RE.fullmatch(event["external_id"])
    if not match or int(match[1]) > MAX_INT64:
        raise ValueError("invalid page event sequence")
    seq = int(match[1])
    manifest = load_manifest(_ARTIFACTS_MANIFEST)
    status, data = detail_http.run_detail(
        _read_context(
            f"http://{LOOPBACK}:{manifest.port}{manifest.route}/api/events/{seq}/context",
            deadline,
        )
    )
    if status == 404:
        raise PageEventMissing
    if status != 200:
        raise ValueError("page context request failed")
    try:
        body = parse_json_bytes(data)
    except (UnicodeError, RecursionError, OverflowError, ValueError) as exc:
        raise ValueError("invalid page context json") from exc
    if not isinstance(body, dict) or set(body) != _CONTEXT_KEYS:
        raise ValueError("invalid page context envelope")
    context_type = body["type"]
    if context_type not in ("page_live", "page_revoked"):
        raise ValueError("invalid page context type")
    producer_event = validate_page_event(body["event"])
    _check_event_match(event, producer_event, seq)
    revoked = context_type == "page_revoked"
    change = _validate_change(body["change"], producer_event, revoked=revoked)
    if revoked:
        if body["page"] is not None:
            raise ValueError("revoked page context must have null page")
        return {
            "type": "neenmachine_page_revoked",
            "page": None,
            "change": change,
        }
    page = _validate_page_summary(body["page"], producer_event["object_id"])
    return {
        "type": "neenmachine_page_live",
        "page": page,
        "change": change,
    }
