"""The single parser and canonical emitter for the board/v1 semantic document."""

import json
import re
from dataclasses import dataclass
from typing import Any

from .model import BoardError

MAX_STRUCTURE_BYTES = 256 * 1024
_LIMITS = {"node": 200, "text": 100, "container": 30, "group": 50, "connection": 300}
_ID = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")
_BIDI = {*(range(0x202A, 0x202F)), *(range(0x2066, 0x206A)), 0x200E, 0x200F}


@dataclass(frozen=True)
class Location:
    line: int
    column: int
    byte_offset: int


class _ParseFailure(Exception):
    def __init__(self, detail: str, location: Location):
        self.detail = detail
        self.location = location


def quote(value: str) -> str:
    """Emit one physical-line JSON string with the board canonical escapes."""
    output = ['"']
    escapes = {
        34: '\\"',
        92: "\\\\",
        10: "\\n",
        13: "\\r",
        9: "\\t",
        8: "\\b",
        12: "\\f",
    }
    for character in value:
        scalar = ord(character)
        if 0xD800 <= scalar <= 0xDFFF:
            raise ValueError("invalid Unicode scalar value")
        if scalar in escapes:
            output.append(escapes[scalar])
        elif scalar < 32:
            output.append(f"\\u{scalar:04x}")
        elif scalar in _BIDI:
            output.append(f"\\u{scalar:04X}")
        else:
            output.append(character)
    output.append('"')
    return "".join(output)


def _location(text: str, line: int, column0: int, line_start: int) -> Location:
    absolute = line_start + column0
    return Location(line, column0 + 1, len(text[:absolute].encode("utf-8")))


def _fail(text: str, line: int, column0: int, line_start: int, detail: str) -> None:
    raise _ParseFailure(detail, _location(text, line, column0, line_start))


def _quoted_token(
    text: str, raw: str, line: int, line_start: int, index: int
) -> tuple[str, int]:
    try:
        value, end = json.JSONDecoder().raw_decode(raw, index)
    except json.JSONDecodeError as exc:
        _fail(text, line, exc.pos, line_start, "invalid JSON string")
    if not isinstance(value, str):
        _fail(text, line, index, line_start, "expected a JSON string")
    return value, end


def _tokens(
    text: str, raw: str, line: int, line_start: int
) -> list[tuple[str, Location]]:
    tokens: list[tuple[str, Location]] = []
    index = 0
    while index < len(raw):
        index += len(raw[index:]) - len(raw[index:].lstrip(" "))
        if index == len(raw):
            break
        location = _location(text, line, index, line_start)
        if raw[index] == '"':
            value, index = _quoted_token(text, raw, line, line_start, index)
        else:
            end = raw.find(" ", index)
            index, end = (len(raw), len(raw)) if end == -1 else (end, end)
            value = raw[location.column - 1 : end]
        tokens.append((value, location))
    return tokens


def _bounded(value: str, *, connection: bool = False) -> bool:
    try:
        bytes_ = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    return len(value) <= (200 if connection else 500) and bytes_ <= (
        800 if connection else 2000
    )


def _node(values: list[str]) -> dict[str, Any] | None:
    if len(values) != 7 or values[3] != "shape" or values[5] != "in":
        return None
    return {
        "kind": "node",
        "id": values[1],
        "label": values[2],
        "shape": values[4],
        "parent": values[6],
    }


def _text(values: list[str]) -> dict[str, Any] | None:
    if len(values) != 5 or values[3] != "in":
        return None
    return {"kind": "text", "id": values[1], "text": values[2], "parent": values[4]}


def _container(values: list[str]) -> dict[str, Any] | None:
    if len(values) != 7 or values[3] != "direction" or values[5] != "in":
        return None
    return {
        "kind": "container",
        "id": values[1],
        "label": values[2],
        "direction": values[4],
        "parent": values[6],
    }


def _group(values: list[str]) -> dict[str, Any] | None:
    if len(values) != 5 or values[3] != "members":
        return None
    return {
        "kind": "group",
        "id": values[1],
        "label": values[2],
        "members": values[4].split(","),
    }


def _connection(values: list[str]) -> dict[str, Any] | None:
    valid = (
        len(values) in (5, 7)
        and values[3] == "->"
        and (len(values) == 5 or values[5] == "label")
    )
    if not valid:
        return None
    item = {
        "kind": "connection",
        "id": values[1],
        "from": values[2],
        "to": values[4],
    }
    if len(values) == 7:
        item["label"] = values[6]
    return item


_RECORDS = {
    "node": _node,
    "text": _text,
    "container": _container,
    "group": _group,
    "connect": _connection,
}


def _record(
    text: str,
    token: list[tuple[str, Location]],
    line: int,
    line_start: int,
) -> dict[str, Any]:
    values = [value for value, _ in token]
    kind = values[0] if values else ""
    parser = _RECORDS.get(kind)
    item = parser(values) if parser else None
    if item is None:
        column = token[min(len(token) - 1, 1)][1].column - 1 if token else 0
        _fail(text, line, column, line_start, f"invalid {kind or 'empty'} record")
    return item


def _register(
    text: str,
    item: dict[str, Any],
    token: list[tuple[str, Location]],
    line: int,
    line_start: int,
    locations: dict[str, Location],
    counts: dict[str, int],
    items: list[dict[str, Any]],
) -> None:
    identifier = item["id"]
    identifier_column = token[1][1].column - 1
    if not _ID.fullmatch(identifier):
        _fail(text, line, identifier_column, line_start, "invalid semantic ID")
    if identifier in locations:
        _fail(text, line, identifier_column, line_start, f"duplicate ID {identifier}")
    value = item.get("label", item.get("text", ""))
    if not _bounded(value, connection=item["kind"] == "connection"):
        _fail(
            text,
            line,
            token[2][1].column - 1,
            line_start,
            "text exceeds its code-point or UTF-8 byte limit",
        )
    locations[identifier] = token[0][1]
    counts[item["kind"]] += 1
    if counts[item["kind"]] > _LIMITS[item["kind"]] or len(items) >= 500:
        _fail(
            text,
            line,
            0,
            line_start,
            "semantic item count exceeds the board/v1 limit",
        )
    items.append(item)


def _parse_content_line(
    structure_text: str,
    raw: str,
    line_number: int,
    line_start: int,
    saw_format: bool,
    locations: dict[str, Location],
    counts: dict[str, int],
    items: list[dict[str, Any]],
) -> bool:
    stripped = raw.lstrip(" ")
    if not stripped or stripped.startswith("#"):
        return saw_format
    token = _tokens(structure_text, raw, line_number, line_start)
    if not saw_format:
        if [value for value, _ in token] != ["format", "board/v1"]:
            _fail(
                structure_text,
                line_number,
                0,
                line_start,
                "expected 'format board/v1'",
            )
        return True
    item = _record(structure_text, token, line_number, line_start)
    _register(
        structure_text,
        item,
        token,
        line_number,
        line_start,
        locations,
        counts,
        items,
    )
    return True


def _parse_lines(
    structure_text: str,
) -> tuple[list[dict[str, Any]], dict[str, Location]]:
    items: list[dict[str, Any]] = []
    locations: dict[str, Location] = {}
    counts = {kind: 0 for kind in _LIMITS}
    saw_format = False
    line_start = 0
    lines = structure_text.split("\n")
    for line_number, segment in enumerate(lines, 1):
        raw_with_end = segment + ("\n" if line_number < len(lines) else "")
        saw_format = _parse_content_line(
            structure_text,
            segment.removesuffix("\r"),
            line_number,
            line_start,
            saw_format,
            locations,
            counts,
            items,
        )
        line_start += len(raw_with_end)
    if not saw_format:
        _fail(structure_text, 1, 0, 0, "expected 'format board/v1'")
    return items, locations


def parse(structure_text: str) -> dict[str, Any]:
    try:
        size = len(structure_text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise BoardError(
            422,
            "invalid_structure",
            "structure_text contains an invalid Unicode scalar value.",
        ) from exc
    if size > MAX_STRUCTURE_BYTES:
        raise BoardError(
            413, "board_too_large", "structure_text exceeds the 256 KiB limit."
        )
    try:
        items, locations = _parse_lines(structure_text)
        _validate(items, locations)
    except _ParseFailure as exc:
        raise BoardError(
            422,
            "invalid_structure",
            exc.detail,
            fields={
                "location": {
                    "line": exc.location.line,
                    "column": exc.location.column,
                    "byte_offset": exc.location.byte_offset,
                }
            },
        ) from exc
    return {"format": "board/v1", "items": items}


def _reject(detail: str, location: Location) -> None:
    raise _ParseFailure(detail, location)


def _validate_node(item: dict[str, Any], location: Location, _: dict[str, Any]) -> None:
    if item["shape"] not in {"box", "ellipse", "diamond", "database"}:
        _reject("invalid node shape", location)


def _validate_container(
    item: dict[str, Any], location: Location, _: dict[str, Any]
) -> None:
    if item["direction"] not in {"right", "down"}:
        _reject("invalid container direction", location)


def _validate_connection(
    item: dict[str, Any], location: Location, by_id: dict[str, Any]
) -> None:
    if item["from"] == item["to"]:
        _reject("connection endpoints must differ", location)
    for endpoint in (item["from"], item["to"]):
        target = by_id.get(endpoint)
        if target is None or target["kind"] not in {"node", "container"}:
            _reject(f"invalid connection endpoint {endpoint}", location)


def _validate_group(
    item: dict[str, Any], location: Location, by_id: dict[str, Any]
) -> None:
    if not 2 <= len(item["members"]) <= 100 or len(set(item["members"])) != len(
        item["members"]
    ):
        _reject("group requires 2–100 unique members", location)
    members = [by_id.get(value) for value in item["members"]]
    if any(
        member is None or member["kind"] not in {"node", "text", "container"}
        for member in members
    ):
        _reject("group has an invalid member", location)
    if len({member["parent"] for member in members if member}) != 1:
        _reject("group members must share one parent", location)


def _validate_parent(
    item: dict[str, Any], location: Location, containers: set[str]
) -> None:
    if (
        item["kind"] in {"node", "text", "container"}
        and item["parent"] != "root"
        and item["parent"] not in containers
    ):
        _reject(f"unknown parent {item['parent']}", location)


_VALIDATORS = {
    "node": _validate_node,
    "container": _validate_container,
    "connection": _validate_connection,
    "group": _validate_group,
}


def _validate_container_chain(
    container: str, by_id: dict[str, Any], locations: dict[str, Location]
) -> None:
    seen: set[str] = set()
    current = container
    depth = 0
    while current != "root":
        if current in seen:
            _reject("container cycle", locations[container])
        seen.add(current)
        depth += 1
        if depth > 3:
            _reject("container nesting exceeds depth 3", locations[container])
        current = by_id[current]["parent"]


def _validate(items: list[dict[str, Any]], locations: dict[str, Location]) -> None:
    by_id = {item["id"]: item for item in items}
    containers = {item["id"] for item in items if item["kind"] == "container"}
    for item in items:
        location = locations[item["id"]]
        _validate_parent(item, location, containers)
        validator = _VALIDATORS.get(item["kind"])
        if validator:
            validator(item, location, by_id)
    for container in containers:
        _validate_container_chain(container, by_id, locations)


def emit(document: dict[str, Any]) -> str:
    lines = ["format board/v1"]
    for item in document["items"]:
        kind = item["kind"]
        if kind == "node":
            lines.append(
                f"node {item['id']} {quote(item['label'])} shape {item['shape']} in {item['parent']}"
            )
        elif kind == "text":
            lines.append(f"text {item['id']} {quote(item['text'])} in {item['parent']}")
        elif kind == "container":
            lines.append(
                f"container {item['id']} {quote(item['label'])} direction {item['direction']} in {item['parent']}"
            )
        elif kind == "group":
            lines.append(
                f"group {item['id']} {quote(item['label'])} members {','.join(item['members'])}"
            )
        else:
            suffix = f" label {quote(item['label'])}" if "label" in item else ""
            lines.append(f"connect {item['id']} {item['from']} -> {item['to']}{suffix}")
    return "\n".join(lines) + "\n"
