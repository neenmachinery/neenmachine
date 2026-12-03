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


def _tokens(
    text: str, raw: str, line: int, line_start: int
) -> list[tuple[str, Location]]:
    tokens: list[tuple[str, Location]] = []
    index = 0
    decoder = json.JSONDecoder()
    while index < len(raw):
        while index < len(raw) and raw[index] == " ":
            index += 1
        if index == len(raw):
            break
        location = _location(text, line, index, line_start)
        if raw[index] == '"':
            try:
                value, end = decoder.raw_decode(raw, index)
            except json.JSONDecodeError as exc:
                _fail(text, line, exc.pos, line_start, "invalid JSON string")
            if not isinstance(value, str):
                _fail(text, line, index, line_start, "expected a JSON string")
            tokens.append((value, location))
            index = end
        else:
            end = index
            while end < len(raw) and raw[end] != " ":
                end += 1
            tokens.append((raw[index:end], location))
            index = end
    return tokens


def _bounded(value: str, *, connection: bool = False) -> bool:
    try:
        bytes_ = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    return len(value) <= (200 if connection else 500) and bytes_ <= (
        800 if connection else 2000
    )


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
    items: list[dict[str, Any]] = []
    locations: dict[str, Location] = {}
    counts = {kind: 0 for kind in _LIMITS}
    saw_format = False
    line_start = 0
    try:
        lines = structure_text.split("\n")
        for line_number, segment in enumerate(lines, 1):
            raw_with_end = segment + ("\n" if line_number < len(lines) else "")
            raw = segment.removesuffix("\r")
            stripped = raw.lstrip(" ")
            if not stripped or stripped.startswith("#"):
                line_start += len(raw_with_end)
                continue
            token = _tokens(structure_text, raw, line_number, line_start)
            values = [value for value, _ in token]
            if not saw_format:
                if values != ["format", "board/v1"]:
                    _fail(
                        structure_text,
                        line_number,
                        0,
                        line_start,
                        "expected 'format board/v1'",
                    )
                saw_format = True
                line_start += len(raw_with_end)
                continue
            kind = values[0] if values else ""
            item: dict[str, Any]
            if (
                kind == "node"
                and len(values) == 7
                and values[3] == "shape"
                and values[5] == "in"
            ):
                item = {
                    "kind": "node",
                    "id": values[1],
                    "label": values[2],
                    "shape": values[4],
                    "parent": values[6],
                }
            elif kind == "text" and len(values) == 5 and values[3] == "in":
                item = {
                    "kind": "text",
                    "id": values[1],
                    "text": values[2],
                    "parent": values[4],
                }
            elif (
                kind == "container"
                and len(values) == 7
                and values[3] == "direction"
                and values[5] == "in"
            ):
                item = {
                    "kind": "container",
                    "id": values[1],
                    "label": values[2],
                    "direction": values[4],
                    "parent": values[6],
                }
            elif kind == "group" and len(values) == 5 and values[3] == "members":
                item = {
                    "kind": "group",
                    "id": values[1],
                    "label": values[2],
                    "members": values[4].split(","),
                }
            elif (
                kind == "connect"
                and len(values) in (5, 7)
                and values[3] == "->"
                and (len(values) == 5 or values[5] == "label")
            ):
                item = {
                    "kind": "connection",
                    "id": values[1],
                    "from": values[2],
                    "to": values[4],
                }
                if len(values) == 7:
                    item["label"] = values[6]
            else:
                column = token[min(len(token) - 1, 1)][1].column - 1 if token else 0
                _fail(
                    structure_text,
                    line_number,
                    column,
                    line_start,
                    f"invalid {kind or 'empty'} record",
                )
            identifier = item["id"]
            if not _ID.fullmatch(identifier):
                _fail(
                    structure_text,
                    line_number,
                    token[1][1].column - 1,
                    line_start,
                    "invalid semantic ID",
                )
            if identifier in locations:
                _fail(
                    structure_text,
                    line_number,
                    token[1][1].column - 1,
                    line_start,
                    f"duplicate ID {identifier}",
                )
            text_value = item.get("label", item.get("text", ""))
            if not _bounded(text_value, connection=kind == "connect"):
                _fail(
                    structure_text,
                    line_number,
                    token[2][1].column - 1,
                    line_start,
                    "text exceeds its code-point or UTF-8 byte limit",
                )
            locations[identifier] = token[0][1]
            counts[item["kind"]] += 1
            if counts[item["kind"]] > _LIMITS[item["kind"]] or len(items) >= 500:
                _fail(
                    structure_text,
                    line_number,
                    0,
                    line_start,
                    "semantic item count exceeds the board/v1 limit",
                )
            items.append(item)
            line_start += len(raw_with_end)
        if not saw_format:
            _fail(structure_text, 1, 0, 0, "expected 'format board/v1'")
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


def _validate(items: list[dict[str, Any]], locations: dict[str, Location]) -> None:
    by_id = {item["id"]: item for item in items}
    containers = {item["id"] for item in items if item["kind"] == "container"}
    for item in items:
        location = locations[item["id"]]

        def reject(detail: str, item_location: Location = location) -> None:
            raise _ParseFailure(detail, item_location)

        if item["kind"] == "node" and item["shape"] not in {
            "box",
            "ellipse",
            "diamond",
            "database",
        }:
            reject("invalid node shape")
        if item["kind"] == "container" and item["direction"] not in {"right", "down"}:
            reject("invalid container direction")
        if (
            item["kind"] in {"node", "text", "container"}
            and item["parent"] != "root"
            and item["parent"] not in containers
        ):
            reject(f"unknown parent {item['parent']}")
        if item["kind"] == "connection":
            if item["from"] == item["to"]:
                reject("connection endpoints must differ")
            for endpoint in (item["from"], item["to"]):
                if endpoint not in by_id or by_id[endpoint]["kind"] not in {
                    "node",
                    "container",
                }:
                    reject(f"invalid connection endpoint {endpoint}")
        if item["kind"] == "group":
            if not 2 <= len(item["members"]) <= 100 or len(set(item["members"])) != len(
                item["members"]
            ):
                reject("group requires 2–100 unique members")
            members = [by_id.get(value) for value in item["members"]]
            if any(
                member is None or member["kind"] not in {"node", "text", "container"}
                for member in members
            ):
                reject("group has an invalid member")
            if len({member["parent"] for member in members if member}) != 1:
                reject("group members must share one parent")
    for container in containers:
        seen: set[str] = set()
        current = container
        depth = 0
        while current != "root":
            if current in seen:
                raise _ParseFailure("container cycle", locations[container])
            seen.add(current)
            depth += 1
            if depth > 3:
                raise _ParseFailure(
                    "container nesting exceeds depth 3", locations[container]
                )
            current = by_id[current]["parent"]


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
