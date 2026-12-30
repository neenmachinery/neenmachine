import http.client
import json
import logging
import os
import re
import shutil
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unicodedata import category

from nm_core.config import data_dir
from nm_core.errors import SafeError
from nm_core.manifest import LOOPBACK, load_manifest

from . import store
from .model import BOARD_KINDS, PAGE_KINDS, TASK_KINDS, Event, utc_timestamp

_LOG = logging.getLogger("nm_core.activity.neenmachine")
_ARTIFACTS_MANIFEST = (
    Path(__file__).resolve().parents[4] / "services/artifacts/service.toml"
)
_BOARD_MANIFEST = Path(__file__).resolve().parents[4] / "services/board/service.toml"
_TASKS_MANIFEST = Path(__file__).resolve().parents[4] / "services/tasks/service.toml"
_TASK_PAGE = 200
_FEED_PAGE = 200
_MAX_FEED_PAGE_BYTES = 8 * 1024 * 1024
_MAX_FEED_PAGES = 1000
MAX_ACTIVITY_METADATA_BYTES = 20_480
MAX_INT32 = 2**31 - 1
MAX_INT64 = 2**63 - 1
_HEX32_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)
_UTC_STAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z",
    re.ASCII,
)
_FEED_KEYS = frozenset({"events", "next_after", "has_more"})
_EVENT_KEYS = frozenset(
    {"id", "kind", "object_id", "event_title", "author", "occurred_at", "metadata"}
)
_AUTHOR_KEYS = frozenset({"name", "login"})
_ARTIFACT_LIMIT = 50
# Pages back through a burst of uploads; older ones past the bound are skipped.
_ARTIFACT_PAGE, _ARTIFACT_BOUND = 200, 1000
# shortcut: checks only the newest upload events each poll; page through them if
# uploads ever outgrow this.
_PRUNE_LIMIT = 500
# The same limit as `bin/nm doctor`'s backup check.
_BACKUP_STALE = timedelta(hours=36)


class FeedUnavailable(SafeError):
    """A local feed could not be read; its cursor stays where it was."""


def _dashboard(path: str) -> dict:
    with closing(http.client.HTTPConnection(LOOPBACK, 8100, timeout=5)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("dashboard is unavailable")
        return json.load(response)


def _event(kind: str, title: str, at: str, identity: tuple, extra: dict) -> Event:
    external_id = json.dumps((kind, *identity), separators=(",", ":"))
    return Event(
        "neenmachine", kind, title, "/", "dashboard", None, at, external_id, extra
    )


def _doctor_edge(doctor: dict, state: list | None) -> tuple[list[Event], list]:
    """The doctor edge, if any, and the sorted failing check names."""
    names, at = doctor["failed_checks"], doctor["checked_at"]
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError("invalid doctor result")
    at = utc_timestamp(datetime.fromisoformat(at))
    failing = sorted(set(names))
    if state is None:
        return [], failing
    # A new failing check is a new edge; a check that recovers while others still
    # fail is not.
    if set(failing) - set(state):
        count = len(failing)
        shown = ", ".join(failing[:3]) + (f" +{count - 3}" if count > 3 else "")
        extra = {"failed_checks": ", ".join(failing), "failed_count": count}
        return [
            _event("doctor_failed", f"doctor failed: {shown}", at, (at,), extra)
        ], failing
    if state and not failing:
        return [_event("doctor_ok", "doctor passes again", at, (at,), {})], failing
    return [], failing


def _backup_edge(
    newest: str, state: bool | None, now: datetime
) -> tuple[list[Event], bool]:
    """The backup edge, if any, and whether the newest backup is stale.

    The observation time is part of the identity: the newest set can be removed and
    the age fall back to an older stamp that already had an edge.
    """
    newest_at = datetime.fromisoformat(newest)
    stale = now - newest_at > _BACKUP_STALE
    if state is None or stale == state:
        return [], stale
    stamp, seen = utc_timestamp(newest_at), utc_timestamp(now)
    if stale:
        at = utc_timestamp(newest_at + _BACKUP_STALE)
        title, kind = "no complete backup for over 36 h", "backup_stale"
    else:
        at, title, kind = stamp, "backups are current again", "backup_ok"
    return [_event(kind, title, at, (stamp, seen), {})], stale


def _diff_checks(
    checks: dict | None, previous: dict | None, now: datetime
) -> tuple[list[Event], dict]:
    """Edge events for doctor and backup age, and their next state.

    State is the failing doctor check names and whether the backup is stale. An
    unknown value keeps the old state; the first known value sets it silently.
    """
    old = previous or {}
    doctor_state, backup_state = old.get("doctor_failed"), old.get("backup_stale")
    events: list[Event] = []
    doctor = checks.get("doctor") if checks else None
    if doctor is not None:
        found, doctor_state = _doctor_edge(doctor, doctor_state)
        events += found
    newest = (checks.get("backup") or {}).get("newest_at") if checks else None
    if newest is not None:
        found, backup_state = _backup_edge(newest, backup_state, now)
        events += found
    return events, {"doctor_failed": doctor_state, "backup_stale": backup_state}


def _poll_checks(previous: dict | None, now: datetime) -> tuple[list[Event], dict]:
    try:
        checks = _dashboard("/api/checks")
        return _diff_checks(checks, previous, now)
    except (
        OSError,
        http.client.HTTPException,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        _LOG.warning("skipping doctor and backup activity: could not read checks")
        return _diff_checks(None, previous, now)


def _artifact_events(body: object, route: str) -> list[Event]:
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise TypeError("invalid artifacts listing")
    events = []
    for item in body["items"]:
        if not isinstance(item, dict):
            continue
        artifact_id, name, created_at = (
            item.get(key) for key in ("id", "name", "created_at")
        )
        if (
            not isinstance(artifact_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", artifact_id)
            or not isinstance(name, str)
            or not name
            or not isinstance(created_at, str)
        ):
            continue
        try:
            at = utc_timestamp(datetime.fromisoformat(created_at))
            name.encode("utf-8")
        except ValueError, OverflowError:
            continue
        events.append(
            Event(
                "neenmachine",
                "artifact_uploaded",
                f"uploaded {name}",
                f"{route}/{artifact_id}",
                "artifacts",
                None,
                at,
                f"artifact_uploaded:{artifact_id}",
                {},
            )
        )
    return events


def _scratch_folder(body: object) -> str | None:
    """The id of the root folder named scratch, from a root listing."""
    if not isinstance(body, dict) or not isinstance(body.get("folders"), list):
        raise TypeError("invalid artifacts listing")
    for folder in body["folders"]:
        if isinstance(folder, dict) and folder.get("name") == "scratch":
            folder_id = folder.get("id")
            if not isinstance(folder_id, str) or not re.fullmatch(
                r"[0-9a-f]{32}", folder_id
            ):
                raise TypeError("invalid artifacts folder")
            return folder_id
    return None


def _head_artifact(body: object) -> str | None:
    """The id of the newest active file across all folders, from a limit=1 listing."""
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise TypeError("invalid artifacts listing")
    if not body["items"]:
        return None
    item = body["items"][0]
    if not isinstance(item, dict):
        raise TypeError("invalid artifacts listing")
    artifact_id = item.get("id")
    if not isinstance(artifact_id, str) or not _HEX32_RE.fullmatch(artifact_id):
        raise TypeError("invalid artifact id")
    return artifact_id


def _newest_seen_artifact(seen_ids: list[str]) -> str | None:
    prefix = "artifact_uploaded:"
    for external_id in seen_ids:
        artifact_id = external_id.removeprefix(prefix)
        if _HEX32_RE.fullmatch(artifact_id):
            return artifact_id
    return None


def _poll_artifacts(cursor: str | None = None) -> tuple[list[Event], str | None]:
    if cursor is not None and (
        not isinstance(cursor, str) or not _HEX32_RE.fullmatch(cursor)
    ):
        cursor = None
    seen_ids = store.external_ids("neenmachine", "artifact_uploaded", _PRUNE_LIMIT)
    seen = set(seen_ids)
    first_run = cursor is None and not seen
    # The first run takes only the newest uploads; it does not backfill history.
    limit = _ARTIFACT_LIMIT if first_run else _ARTIFACT_PAGE
    after = cursor if cursor is not None else _newest_seen_artifact(seen_ids)
    events: list[Event] = []
    next_cursor = cursor
    try:
        manifest = load_manifest(_ARTIFACTS_MANIFEST)
        with closing(
            http.client.HTTPConnection(LOOPBACK, manifest.port, timeout=5)
        ) as conn:
            # One cheap limit=1 read returns both root folders (for scratch) and
            # the global newest active file id (high-water mark past scratch).
            conn.request("GET", f"{manifest.route}/api/files?limit=1&include_total=0")
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("artifacts is unavailable")
            probe = json.load(response)
            scratch = _scratch_folder(probe)
            head = _head_artifact(probe)
            if head is None or (cursor is not None and head == cursor):
                return [], cursor
            next_cursor = head
            # The poll stops on a short page or a known item; it doesn't need a total.
            base = f"{manifest.route}/api/files?limit={limit}&include_total=0"
            # Synced scratch files would flood the feed and push real uploads past the bound.
            if scratch:
                base += f"&exclude={scratch}"

            def fetch_pages(after_id: str | None) -> list[Event] | None:
                files = f"{base}&after={after_id}" if after_id else base
                collected: list[Event] = []
                for offset in range(0, _ARTIFACT_BOUND, limit):
                    conn.request("GET", f"{files}&offset={offset}")
                    response = conn.getresponse()
                    if response.status == 422 and after_id is not None:
                        response.read()
                        return None
                    if response.status != 200:
                        raise ValueError("artifacts is unavailable")
                    body = json.load(response)
                    page = _artifact_events(body, manifest.route)
                    collected += page
                    if (
                        first_run
                        or len(body["items"]) < limit
                        or any(event.external_id in seen for event in page)
                    ):
                        break
                return collected

            fetched = fetch_pages(after)
            if fetched is None:
                # Cursor file was permanently purged; fall back to bounded scan.
                fetched = fetch_pages(None)
                if fetched is None:
                    raise ValueError("artifacts is unavailable")
            events = fetched
    except OSError, http.client.HTTPException, TypeError, ValueError:
        # A partial burst would hide its older pages behind the newer ones next poll.
        raise FeedUnavailable(
            "skipping artifacts activity: could not read artifacts listing"
        ) from None
    # Pruning removes these; inserting them again would repeat them with new ids.
    cutoff = store.retention_cutoff()
    return [event for event in events if event.occurred_at >= cutoff], next_cursor


def _artifact_gone(conn: http.client.HTTPConnection, route: str, artifact_id: str):
    """True only on the artifacts API's own 404; None when artifacts did not answer."""
    conn.request("GET", f"{route}/api/files/{artifact_id}")
    response = conn.getresponse()
    body = response.read()
    if response.status == 200:
        return False
    if response.status == 404:
        try:
            # Any other 404 (wrong route, another app on the port) proves nothing.
            if json.loads(body) == {"detail": "Artifact not found"}:
                return True
        except ValueError:
            pass
    return None


def prune_artifacts() -> None:
    """Drop upload events whose file is gone; an artifacts outage keeps them all.

    The runner calls it on the slow neenmachine schedule (it makes many requests),
    under the artifacts feed's lock."""
    prefix, deleted = "artifact_uploaded:", []
    try:
        manifest = load_manifest(_ARTIFACTS_MANIFEST)
        with closing(
            http.client.HTTPConnection(LOOPBACK, manifest.port, timeout=5)
        ) as conn:
            for external_id in store.external_ids(
                "neenmachine", "artifact_uploaded", _PRUNE_LIMIT
            ):
                artifact_id = external_id.removeprefix(prefix)
                if not re.fullmatch(r"[0-9a-f]{32}", artifact_id):
                    continue
                gone = _artifact_gone(conn, manifest.route, artifact_id)
                if gone is None:
                    break
                if gone:
                    deleted.append(external_id)
    except OSError, http.client.HTTPException, ValueError:
        # Unchecked events wait for the next poll; only proven deletions go.
        _LOG.warning("artifact pruning stopped: could not reach artifacts")
    store.delete_events("neenmachine", deleted)


def _task_page(body: dict, route: str, after: int) -> tuple[list[Event], int]:
    rows, next_after, has_more = body["events"], body["next_after"], body["has_more"]
    if (
        not isinstance(rows, list)
        or len(rows) > _TASK_PAGE
        or type(next_after) is not int
        or type(has_more) is not bool
        or (has_more and len(rows) != _TASK_PAGE)
    ):
        raise ValueError("invalid tasks page")
    events = []
    last = after
    for row in rows:
        seq, kind = row["id"], row["kind"]
        project, ticket = row["project_key"], row["ticket_key"]
        author = row["author"]
        login = author["login"]
        if (
            type(seq) is not int
            # Deleted projects leave holes in the sequence.
            or not last < seq <= 2**63 - 1
            or kind not in TASK_KINDS
            or not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", project)
            or (login is not None and (not isinstance(login, str) or not login))
        ):
            raise ValueError("invalid tasks row")
        if kind == "project_deleted":
            if ticket is not None:
                raise ValueError("unexpected ticket for deleted project")
            expected_url = f"{route}?view=projects&q={project}"
        else:
            if not re.fullmatch(rf"{project}-[1-9][0-9]{{0,18}}", ticket):
                raise ValueError("invalid tasks ticket key")
            expected_url = f"{route}?view=tickets&project={project}&id={ticket}"

        title, url, at, actor = (
            row["title"],
            row["url"],
            row["occurred_at"],
            author["name"],
        )
        before, after_status = row.get("before_status"), row.get("after_status")
        if (
            any(
                v is not None and not isinstance(v, str) for v in (before, after_status)
            )
            or not isinstance(title, str)
            or not title.strip()
            or not isinstance(actor, str)
            or not actor
            or url != expected_url
            or at != utc_timestamp(datetime.fromisoformat(at))
        ):
            raise ValueError("invalid tasks event")
        title.encode("utf-8")
        actor.encode("utf-8")
        if login is not None:
            login.encode("utf-8")
        events.append(
            Event(
                "neenmachine",
                kind,
                title,
                url,
                project,
                actor,
                at,
                f"task_event:{seq}",
                {
                    "ticket": ticket,
                    "project": project,
                    "from_status": before,
                    "to_status": after_status,
                },
            )
        )
        last = seq

    if next_after != last:
        raise ValueError("tasks cursor does not match page")
    return events, next_after


def _poll_tasks(after: int) -> tuple[list[Event], int]:
    try:
        manifest = load_manifest(_TASKS_MANIFEST)
        with closing(
            http.client.HTTPConnection(LOOPBACK, manifest.port, timeout=5)
        ) as conn:
            conn.request(
                "GET", f"{manifest.route}/api/events?after={after}&limit={_TASK_PAGE}"
            )
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("tasks is unavailable")
            return _task_page(json.load(response), manifest.route, after)
    except (
        OSError,
        http.client.HTTPException,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ):
        raise FeedUnavailable(
            "skipping tasks activity: could not read tasks events"
        ) from None


def reject_json_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant: {token}")


def parse_json_bytes(raw: bytes | bytearray) -> object:
    return json.loads(raw.decode("utf-8"), parse_constant=reject_json_constant)


def has_disallowed_unicode(value: str) -> bool:
    return any(category(char) in {"Cc", "Cf", "Cs"} for char in value)


def utf8_bytes(value: str) -> bytes:
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("invalid UTF-8 string") from exc


def validate_hex32(value: object) -> str:
    if not isinstance(value, str) or not _HEX32_RE.fullmatch(value):
        raise ValueError("invalid 32-char hex id")
    return value


def validate_bounded_text(
    value: object,
    *,
    max_chars: int,
    max_bytes: int | None = None,
    trimmed: bool = False,
) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= max_chars
        or not value.strip()
        or (trimmed and value != value.strip())
        or has_disallowed_unicode(value)
    ):
        raise ValueError("invalid bounded text")
    encoded = utf8_bytes(value)
    if max_bytes is not None and len(encoded) > max_bytes:
        raise ValueError("text exceeds UTF-8 byte bound")
    return value


def validate_canonical_occurred_at(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 27
        or not _UTC_STAMP_RE.fullmatch(value)
    ):
        raise ValueError("invalid canonical UTC timestamp")
    parsed = datetime.fromisoformat(value)
    if utc_timestamp(parsed) != value:
        raise ValueError("invalid canonical UTC timestamp")
    return value


def validate_iso_timestamp(value: object, *, max_chars: int = 40) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= max_chars
        or has_disallowed_unicode(value)
    ):
        raise ValueError("invalid ISO timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp requires timezone")
    return value


def validate_producer_author(value: object) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != _AUTHOR_KEYS:
        raise ValueError("invalid producer author")
    name, login = value["name"], value["login"]
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 100
        or not name.strip()
        or not name.isprintable()
        or has_disallowed_unicode(name)
        or len(utf8_bytes(name)) > 400
    ):
        raise ValueError("invalid producer author name")
    if login is not None and (
        not isinstance(login, str)
        or not 1 <= len(login) <= 320
        or not login.strip()
        or not login.isprintable()
        or has_disallowed_unicode(login)
        or len(utf8_bytes(login)) > 1280
    ):
        raise ValueError("invalid producer author login")
    return {"name": name, "login": login}


def validate_note_body(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 4000
        or not value.strip()
        or value != value.strip()
        or any(
            category(char) in {"Cf", "Cs"}
            or (category(char) == "Cc" and char not in "\n\t")
            for char in value
        )
    ):
        raise ValueError("invalid note body")
    utf8_bytes(value)
    return value


def validate_board_summary(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 500
        or not value.strip()
        or any(category(char) == "Cs" for char in value)
        or len(utf8_bytes(value)) > 2000
    ):
        raise ValueError("invalid board change summary")
    return value


def validate_canonical_metadata_size(metadata: dict) -> None:
    raw = json.dumps(
        metadata,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    if len(raw) > MAX_ACTIVITY_METADATA_BYTES:
        raise ValueError("activity metadata exceeds byte limit")


def _validate_common_event(row: object, allowed_kinds: tuple[str, ...]) -> dict:
    if not isinstance(row, dict) or set(row) != _EVENT_KEYS:
        raise ValueError("invalid producer event object")
    seq, kind = row["id"], row["kind"]
    if (
        type(seq) is not int
        or not 1 <= seq <= MAX_INT64
        or not isinstance(kind, str)
        or len(kind) > 32
        or not kind.isascii()
        or kind not in allowed_kinds
    ):
        raise ValueError("invalid producer event id or kind")
    object_id = validate_hex32(row["object_id"])
    event_title = validate_bounded_text(
        row["event_title"], max_chars=500, max_bytes=2000
    )
    author = validate_producer_author(row["author"])
    occurred_at = validate_canonical_occurred_at(row["occurred_at"])
    metadata = row["metadata"]
    if not isinstance(metadata, dict):
        raise TypeError("invalid producer event metadata")
    return {
        "id": seq,
        "kind": kind,
        "object_id": object_id,
        "event_title": event_title,
        "author": author,
        "occurred_at": occurred_at,
        "metadata": metadata,
    }


def validate_page_event(row: object) -> dict:
    event = _validate_common_event(row, PAGE_KINDS)
    kind, meta = event["kind"], event["metadata"]
    if kind in ("page_published", "page_updated"):
        expected_keys = {"version", "object_title"}
    elif kind == "page_restored":
        expected_keys = {"version", "restored_from", "object_title"}
    else:  # page_noted
        expected_keys = {"version", "note_id", "object_title", "body"}
    if set(meta) != expected_keys:
        raise ValueError("invalid page event metadata keys")
    version = meta["version"]
    if type(version) is not int or not 1 <= version <= MAX_INT32:
        raise ValueError("invalid page event version")
    validate_bounded_text(meta["object_title"], max_chars=200, trimmed=True)
    if kind == "page_restored":
        restored_from = meta["restored_from"]
        if type(restored_from) is not int or not 1 <= restored_from <= MAX_INT32:
            raise ValueError("invalid page restored_from")
    elif kind == "page_noted":
        note_id = meta["note_id"]
        if type(note_id) is not int or not 1 <= note_id <= MAX_INT64:
            raise ValueError("invalid page note_id")
        validate_note_body(meta["body"])
    validate_canonical_metadata_size(meta)
    return event


def validate_board_event(row: object) -> dict:
    event = _validate_common_event(row, BOARD_KINDS)
    kind, meta = event["kind"], event["metadata"]
    if kind == "board_updated":
        expected_keys = {"revision", "operation_id", "object_title", "change_summary"}
    else:
        expected_keys = {"revision", "object_title"}
    if set(meta) != expected_keys:
        raise ValueError("invalid board event metadata keys")
    revision = meta["revision"]
    if type(revision) is not int or not 0 <= revision <= MAX_INT64:
        raise ValueError("invalid board event revision")
    if kind == "board_created" and revision != 0:
        raise ValueError("board_created revision must be 0")
    validate_bounded_text(meta["object_title"], max_chars=200, max_bytes=800)
    if kind == "board_updated":
        validate_hex32(meta["operation_id"])
        validate_board_summary(meta["change_summary"])
    validate_canonical_metadata_size(meta)
    return event


def page_event_extra(event: dict) -> dict:
    extra = {
        "page_id": event["object_id"],
        "version": event["metadata"]["version"],
    }
    if event["kind"] == "page_noted":
        extra["note_id"] = event["metadata"]["note_id"]
    return extra


def board_event_extra(event: dict) -> dict:
    extra = {
        "board_id": event["object_id"],
        "revision": event["metadata"]["revision"],
    }
    if event["kind"] == "board_updated":
        extra["operation_id"] = event["metadata"]["operation_id"]
    return extra


def _page_to_activity_event(validated: dict) -> Event:
    author = validated["author"]
    return Event(
        "neenmachine",
        validated["kind"],
        validated["event_title"],
        None,
        "pages",
        author["name"] if author is not None else None,
        validated["occurred_at"],
        f"page_event:{validated['id']}",
        page_event_extra(validated),
    )


def _board_to_activity_event(validated: dict) -> Event:
    author = validated["author"]
    return Event(
        "neenmachine",
        validated["kind"],
        validated["event_title"],
        None,
        "board",
        author["name"] if author is not None else None,
        validated["occurred_at"],
        f"board_event:{validated['id']}",
        board_event_extra(validated),
    )


def _read_feed_json(response: http.client.HTTPResponse) -> object:
    raw = response.read(_MAX_FEED_PAGE_BYTES + 1)
    if len(raw) > _MAX_FEED_PAGE_BYTES:
        raise ValueError("activity feed page too large")
    return parse_json_bytes(raw)


def _validate_feed_page(
    body: object,
    *,
    after: int,
    validate_row: Callable[[object], dict],
    to_event: Callable[[dict], Event],
) -> tuple[list[Event], int, bool]:
    if not isinstance(body, dict) or set(body) != _FEED_KEYS:
        raise ValueError("invalid feed envelope")
    rows, next_after, has_more = body["events"], body["next_after"], body["has_more"]
    if (
        not isinstance(rows, list)
        or len(rows) > _FEED_PAGE
        or type(next_after) is not int
        or not 0 <= next_after <= MAX_INT64
        or type(has_more) is not bool
        or (has_more and len(rows) != _FEED_PAGE)
    ):
        raise ValueError("invalid feed page")
    events: list[Event] = []
    last = after
    for row in rows:
        validated = validate_row(row)
        seq = validated["id"]
        if seq <= last:
            raise ValueError("feed event ids are not strictly increasing")
        events.append(to_event(validated))
        last = seq
    if next_after != last:
        raise ValueError("feed cursor does not match page")
    return events, next_after, has_more


def _poll_producer_feed(
    *,
    manifest_path: Path,
    after: int,
    validate_row: Callable[[object], dict],
    to_event: Callable[[dict], Event],
    warning_message: str,
) -> tuple[list[Event], int]:
    if type(after) is not int or not 0 <= after <= MAX_INT64:
        raise FeedUnavailable(warning_message)
    collected: list[Event] = []
    current = after
    try:
        manifest = load_manifest(manifest_path)
        with closing(
            http.client.HTTPConnection(LOOPBACK, manifest.port, timeout=5)
        ) as conn:
            for _ in range(_MAX_FEED_PAGES):
                conn.request(
                    "GET",
                    f"{manifest.route}/api/events?after={current}&limit={_FEED_PAGE}",
                )
                response = conn.getresponse()
                if response.status != 200:
                    raise ValueError("producer feed unavailable")
                body = _read_feed_json(response)
                page_events, next_after, has_more = _validate_feed_page(
                    body,
                    after=current,
                    validate_row=validate_row,
                    to_event=to_event,
                )
                collected.extend(page_events)
                current = next_after
                if not has_more:
                    return collected, current
            raise ValueError("producer feed exceeded page limit")
    except (
        OSError,
        http.client.HTTPException,
        KeyError,
        TypeError,
        ValueError,
        UnicodeError,
        OverflowError,
        RecursionError,
    ):
        raise FeedUnavailable(warning_message) from None


def _poll_pages(after: int) -> tuple[list[Event], int]:
    return _poll_producer_feed(
        manifest_path=_ARTIFACTS_MANIFEST,
        after=after,
        validate_row=validate_page_event,
        to_event=_page_to_activity_event,
        warning_message="skipping pages activity: could not read pages events",
    )


def _poll_boards(after: int) -> tuple[list[Event], int]:
    return _poll_producer_feed(
        manifest_path=_BOARD_MANIFEST,
        after=after,
        validate_row=validate_board_event,
        to_event=_board_to_activity_event,
        warning_message="skipping board activity: could not read board events",
    )


def _diff(
    dashboard: dict, free_pct: float, threshold: float, previous: dict | None, now: str
) -> tuple[list[Event], dict]:
    if dashboard.get("error") or not isinstance(dashboard["services"], list):
        raise ValueError("dashboard status is unavailable")
    events: list[Event] = []

    def emit(
        kind: str, title: str, scope: str | None, identity: tuple, at: str = now
    ) -> None:
        external_id = json.dumps((kind, *identity), separators=(",", ":"))
        events.append(
            Event(
                "neenmachine",
                kind,
                title,
                None if kind == "deploy" else "/",
                scope,
                None,
                at,
                external_id,
                {},
            )
        )

    revision = dashboard["revision"]
    if not isinstance(revision, str) or not revision:
        raise ValueError("invalid dashboard revision")
    if revision == "unknown":
        revision = previous["revision"] if previous else None
    old_revision = previous["revision"] if previous else None
    if old_revision and revision != old_revision:
        emit("deploy", f"deployed neenmachine at {revision}", "dashboard", (now,))

    services, runs = {}, {}
    for service in dashboard["services"]:
        name, health = service["name"], service["health"]["state"]
        if not isinstance(name, str) or health not in ("up", "down"):
            raise ValueError("invalid dashboard service health")
        services[name] = health
        old_health = previous["services"].get(name) if previous else None
        if old_health and health != old_health:
            emit(
                f"service_{health}",
                f"{name} went down" if health == "down" else f"{name} came back up",
                name,
                (name, now),
            )

        old_runs = previous["runs"].get(name, {}) if previous else {}
        runs[name] = last_runs = {}
        for job in service["schedule"]:
            job_name, status, last_run = job["name"], job["status"], job["last_run_at"]
            if status == "unreadable":
                if job_name in old_runs:
                    last_runs[job_name] = old_runs[job_name]
                continue
            if status not in (None, "ok", "error"):
                raise ValueError("invalid dashboard schedule status")
            at = (
                utc_timestamp(datetime.fromisoformat(last_run))
                if last_run is not None
                else None
            )
            last_runs[job_name] = [status, at]
            if (
                previous
                and status == "error"
                and at
                and old_runs.get(job_name) != [status, at]
            ):
                emit(
                    "run_failed",
                    f"{name} job {job_name} failed",
                    name,
                    (name, job_name, at),
                    at,
                )

    disk_low = free_pct < threshold
    if previous and disk_low and not previous["disk_low"]:
        emit("disk_low", f"data volume has {free_pct:.1f}% free space", None, (now,))
    return events, {
        "revision": revision,
        "services": services,
        "runs": runs,
        "disk_low": disk_low,
    }


def poll(cursor: str | None) -> tuple[list[Event], str | None]:
    threshold = float(os.environ.get("NM_ACTIVITY_DISK_LOW_PERCENT", "10"))
    if not 0 <= threshold <= 100:
        raise ValueError("invalid disk threshold")
    usage = shutil.disk_usage(data_dir())
    previous = json.loads(cursor) if cursor else None
    now = datetime.now(UTC)
    events, next_cursor = _diff(
        _dashboard("/api/services"),
        usage.free / usage.total * 100,
        threshold,
        previous,
        utc_timestamp(now),
    )
    check_events, check_state = _poll_checks(previous, now)
    events += check_events
    # Unknown until the first observation: no key, so the first value sets it silently.
    next_cursor |= {
        key: value for key, value in check_state.items() if value is not None
    }
    return events, json.dumps(next_cursor, separators=(",", ":"))


def _sequence_feed(
    read: Callable[[int], tuple[list[Event], int]], cursor: str | None
) -> tuple[list[Event], str]:
    events, after = read(int(cursor) if cursor else 0)
    return events, str(after)


def poll_tasks(cursor: str | None) -> tuple[list[Event], str]:
    return _sequence_feed(_poll_tasks, cursor)


def poll_pages(cursor: str | None) -> tuple[list[Event], str]:
    return _sequence_feed(_poll_pages, cursor)


def poll_boards(cursor: str | None) -> tuple[list[Event], str]:
    return _sequence_feed(_poll_boards, cursor)


def poll_uploads(cursor: str | None) -> tuple[list[Event], str | None]:
    """Advance the artifacts listing cursor past seen files and synced scratch."""
    return _poll_artifacts(cursor)


# Local feeds the runner reads every few seconds, each under its own cursor row:
# name -> (poll, the feed's key in the combined neenmachine cursor it replaced,
# which the runner takes over once).
FEEDS: dict[
    str, tuple[Callable[[str | None], tuple[list[Event], str | None]], str | None]
] = {
    "tasks": (poll_tasks, "tasks_after"),
    "pages": (poll_pages, "pages_after"),
    "boards": (poll_boards, "boards_after"),
    "artifacts": (poll_uploads, None),
}
