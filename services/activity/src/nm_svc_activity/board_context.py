"""Read one bounded Board snapshot for an Activity event."""

import re

from nm_core.detail_limits import DetailDeadline
from nm_core.manifest import LOOPBACK, load_manifest

from . import detail_http
from .model import BOARD_KINDS
from .neenmachine import (
    _BOARD_MANIFEST,
    MAX_INT64,
    board_event_extra,
    parse_json_bytes,
    utf8_bytes,
    validate_board_event,
    validate_bounded_text,
    validate_hex32,
    validate_iso_timestamp,
)

_MAX_CONTEXT_BYTES = 256 * 1024
_MAX_URL_BYTES = 2048
_SEQ_RE = re.compile(r"board_event:([1-9][0-9]{0,18})", re.ASCII)
_CONTEXT_KEYS = frozenset({"type", "event", "board", "change"})
_BOARD_SUMMARY_KEYS = frozenset(
    {"id", "title", "revision", "updated_at", "url", "render_url"}
)
_CHANGE_TYPES = {
    "board_created": "created",
    "board_renamed": "renamed",
    "board_updated": "updated",
    "board_trashed": "trashed",
    "board_restored": "restored",
}


class BoardEventMissing(Exception):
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


def _validate_board_summary(
    board: object, *, expected_id: str, route: str, trashed: bool
) -> dict:
    if not isinstance(board, dict) or set(board) != _BOARD_SUMMARY_KEYS:
        raise ValueError("invalid board summary")
    board_id = validate_hex32(board["id"])
    if board_id != expected_id:
        raise ValueError("board summary id mismatch")
    title = validate_bounded_text(board["title"], max_chars=200, max_bytes=800)
    revision = board["revision"]
    if type(revision) is not int or not 0 <= revision <= MAX_INT64:
        raise ValueError("invalid board revision")
    updated_at = validate_iso_timestamp(board["updated_at"], max_chars=40)
    url, render_url = board["url"], board["render_url"]
    if trashed:
        expected_url = f"{route}/trash"
        if (
            not isinstance(url, str)
            or url != expected_url
            or len(utf8_bytes(url)) > _MAX_URL_BYTES
            or render_url is not None
        ):
            raise ValueError("invalid trashed board urls")
    else:
        expected_url = f"{route}/{board_id}"
        expected_render = (
            f"{route}/api/boards/{board_id}/render.png?revision={revision}"
        )
        if (
            not isinstance(url, str)
            or url != expected_url
            or len(utf8_bytes(url)) > _MAX_URL_BYTES
            or not isinstance(render_url, str)
            or render_url != expected_render
            or len(utf8_bytes(render_url)) > _MAX_URL_BYTES
        ):
            raise ValueError("invalid live board urls")
    return {
        "id": board_id,
        "title": title,
        "revision": revision,
        "updated_at": updated_at,
        "url": url,
        "render_url": render_url,
    }


def _validate_change(change: object, producer_event: dict) -> dict:
    if not isinstance(change, dict):
        raise TypeError("invalid board change")
    kind, meta = producer_event["kind"], producer_event["metadata"]
    expected_type = _CHANGE_TYPES[kind]
    if kind == "board_updated":
        if (
            set(change)
            != {"type", "revision", "operation_id", "object_title", "change_summary"}
            or change["type"] != expected_type
            or type(change["revision"]) is not int
            or change["revision"] != meta["revision"]
            or not isinstance(change["operation_id"], str)
            or change["operation_id"] != meta["operation_id"]
            or not isinstance(change["object_title"], str)
            or change["object_title"] != meta["object_title"]
            or not isinstance(change["change_summary"], str)
            or change["change_summary"] != meta["change_summary"]
        ):
            raise ValueError("invalid board updated change")
        return {
            "type": expected_type,
            "revision": change["revision"],
            "operation_id": change["operation_id"],
            "object_title": change["object_title"],
            "change_summary": change["change_summary"],
        }
    if (
        set(change) != {"type", "revision", "object_title"}
        or change["type"] != expected_type
        or type(change["revision"]) is not int
        or change["revision"] != meta["revision"]
        or not isinstance(change["object_title"], str)
        or change["object_title"] != meta["object_title"]
    ):
        raise ValueError("invalid board change")
    return {
        "type": expected_type,
        "revision": change["revision"],
        "object_title": change["object_title"],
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
        raise ValueError("board context event mismatch")
    extra = event.get("extra")
    if extra and extra != board_event_extra(producer_event):
        raise ValueError("board context extra mismatch")


def resolve(event: dict, *, deadline: DetailDeadline) -> dict:
    if event.get("kind") not in BOARD_KINDS:
        raise ValueError("invalid board event kind")
    match = _SEQ_RE.fullmatch(event["external_id"])
    if not match or int(match[1]) > MAX_INT64:
        raise ValueError("invalid board event sequence")
    seq = int(match[1])
    manifest = load_manifest(_BOARD_MANIFEST)
    status, data = detail_http.run_detail(
        _read_context(
            f"http://{LOOPBACK}:{manifest.port}{manifest.route}/api/events/{seq}/context",
            deadline,
        )
    )
    if status == 404:
        raise BoardEventMissing
    if status != 200:
        raise ValueError("board context request failed")
    try:
        body = parse_json_bytes(data)
    except (UnicodeError, RecursionError, OverflowError, ValueError) as exc:
        raise ValueError("invalid board context json") from exc
    if not isinstance(body, dict) or set(body) != _CONTEXT_KEYS:
        raise ValueError("invalid board context envelope")
    context_type = body["type"]
    if context_type not in ("board_live", "board_trashed", "board_purged"):
        raise ValueError("invalid board context type")
    producer_event = validate_board_event(body["event"])
    _check_event_match(event, producer_event, seq)
    change = _validate_change(body["change"], producer_event)
    if context_type == "board_purged":
        if body["board"] is not None:
            raise ValueError("purged board context must have null board")
        return {
            "type": "neenmachine_board_purged",
            "board": None,
            "change": change,
        }
    trashed = context_type == "board_trashed"
    board = _validate_board_summary(
        body["board"],
        expected_id=producer_event["object_id"],
        route=manifest.route,
        trashed=trashed,
    )
    return {
        "type": "neenmachine_board_trashed" if trashed else "neenmachine_board_live",
        "board": board,
        "change": change,
    }
