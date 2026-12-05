"""Canonical Excalidraw subset validation and geometry."""

import json
import math
import re
import sys
from dataclasses import dataclass
from typing import Any

from .identity import is_reserved_agent_id
from .model import BoardError

MAX_SCENE_BYTES = 2 * 1024 * 1024
MAX_ELEMENTS = 1000
MAX_POINTS = 100_000
MAX_POINTS_PER_ELEMENT = 20_000
MAX_TEXT_CODEPOINTS = 20_000
MAX_EXTENT = 4096
PADDING = 48
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_COLOR = re.compile(
    r"^(?:transparent|#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{4}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8}))$"
)
_TYPES = frozenset(
    {"freedraw", "text", "rectangle", "ellipse", "diamond", "line", "arrow", "frame"}
)
_COMMON = (
    "id",
    "type",
    "x",
    "y",
    "width",
    "height",
    "angle",
    "strokeColor",
    "backgroundColor",
    "fillStyle",
    "strokeWidth",
    "strokeStyle",
    "roughness",
    "opacity",
    "seed",
    "groupIds",
    "frameId",
    "roundness",
    "boundElements",
    "locked",
)
_TYPE_FIELDS = {
    "rectangle": (),
    "ellipse": (),
    "diamond": (),
    "frame": ("name",),
    "text": (
        "fontSize",
        "fontFamily",
        "text",
        "textAlign",
        "verticalAlign",
        "containerId",
        "originalText",
        "autoResize",
        "lineHeight",
    ),
    "line": (
        "points",
        "lastCommittedPoint",
        "startBinding",
        "endBinding",
        "startArrowhead",
        "endArrowhead",
        "elbowed",
    ),
    "arrow": (
        "points",
        "lastCommittedPoint",
        "startBinding",
        "endBinding",
        "startArrowhead",
        "endArrowhead",
        "elbowed",
    ),
    "freedraw": ("points", "lastCommittedPoint", "pressures", "simulatePressure"),
}
_REQUIRED = frozenset(
    {
        "id",
        "type",
        "x",
        "y",
        "width",
        "height",
        "angle",
        "strokeColor",
        "backgroundColor",
        "fillStyle",
        "strokeWidth",
        "strokeStyle",
        "roughness",
        "opacity",
        "seed",
        "groupIds",
        "frameId",
        "boundElements",
    }
)
_TRANSIENT = frozenset({"version", "versionNonce", "updated", "index", "isDeleted"})


@dataclass(frozen=True)
class Bounds:
    min_x: float
    min_y: float
    max_x: float
    max_y: float

    @property
    def width(self) -> float:
        return self.max_x - self.min_x

    @property
    def height(self) -> float:
        return self.max_y - self.min_y


def _invalid(detail: str) -> BoardError:
    return BoardError(422, "invalid_scene", detail)


def _byte_length(value: str, label: str) -> int:
    try:
        return len(value.encode())
    except UnicodeEncodeError as exc:
        raise _invalid(f"{label} must be valid Unicode.") from exc


def _number(
    value: Any, label: str, minimum: float | None = None, maximum: float | None = None
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(f"{label} must be a finite number.")
    if isinstance(value, int):
        if not -sys.float_info.max <= value <= sys.float_info.max:
            raise _invalid(f"{label} must be a finite number.")
    elif not math.isfinite(value):
        raise _invalid(f"{label} must be a finite number.")
    number = float(value)
    if (
        minimum is not None
        and number < minimum
        or maximum is not None
        and number > maximum
    ):
        raise _invalid(f"{label} is outside the allowed range.")
    return number


def _coordinate(value: Any, label: str) -> float:
    number = _number(value, label)
    if abs(number) > MAX_EXTENT:
        raise BoardError(
            413,
            "board_too_large",
            f"{label} is outside the 4096 CSS-pixel coordinate limit.",
        )
    return number


def _point(value: Any, label: str) -> tuple[float, float]:
    if not isinstance(value, list) or len(value) != 2:
        raise _invalid(f"{label} must be an [x,y] pair.")
    return _coordinate(value[0], f"{label} x"), _coordinate(value[1], f"{label} y")


def _binding(value: Any, label: str) -> None:
    if value is None:
        return
    if not isinstance(value, dict) or set(value) - {
        "elementId",
        "focus",
        "gap",
        "fixedPoint",
    }:
        raise _invalid(f"{label} is not a canonical binding.")
    if not isinstance(value.get("elementId"), str):
        raise _invalid(f"{label}.elementId is required.")
    _number(value.get("focus"), f"{label}.focus", -1, 1)
    _number(value.get("gap"), f"{label}.gap", 0, MAX_EXTENT)
    if value.get("fixedPoint") is not None:
        fixed = value["fixedPoint"]
        if not isinstance(fixed, list) or len(fixed) != 2:
            raise _invalid(f"{label}.fixedPoint must be an [x,y] pair.")
        _number(fixed[0], f"{label}.fixedPoint x", 0, 1)
        _number(fixed[1], f"{label}.fixedPoint y", 0, 1)


def _validate_bound_elements(raw: dict[str, Any], identifier: str) -> None:
    bound = raw["boundElements"]
    if bound is None:
        return
    if not isinstance(bound, list):
        raise _invalid(f"element {identifier} boundElements must be a list or null.")
    references = []
    for reference in bound:
        if (
            not isinstance(reference, dict)
            or set(reference) != {"id", "type"}
            or reference["type"] not in {"text", "arrow"}
            or not isinstance(reference["id"], str)
            or not _ID.fullmatch(reference["id"])
        ):
            raise _invalid(f"element {identifier} has an invalid bound element.")
        references.append((reference["id"], reference["type"]))
    if len(set(references)) != len(references):
        raise _invalid(f"element {identifier} has duplicate bound elements.")


def _validate_roundness(raw: dict[str, Any], identifier: str) -> None:
    roundness = raw.get("roundness")
    expected = (
        3
        if raw["type"] == "rectangle"
        else 2
        if raw["type"] in {"diamond", "line", "arrow"}
        else None
    )
    if roundness is None:
        return
    if (
        not isinstance(roundness, dict)
        or set(roundness) != {"type"}
        or roundness["type"] != expected
    ):
        raise _invalid(f"element {identifier} roundness is not emitted by the canvas.")


def _validate_geometry(raw: dict[str, Any], identifier: str) -> None:
    for key in ("x", "y"):
        _coordinate(raw[key], f"element {identifier} {key}")
    _number(raw["angle"], f"element {identifier} angle", -math.tau, math.tau)
    for key in ("width", "height"):
        _number(raw[key], f"element {identifier} {key}", 0, MAX_EXTENT)
    if raw["strokeWidth"] not in {1, 2, 4}:
        raise _invalid(
            f"element {identifier} strokeWidth is not emitted by the canvas."
        )
    if raw["roughness"] not in {0, 1, 2}:
        raise _invalid(f"element {identifier} roughness is not emitted by the canvas.")
    if (
        isinstance(raw["opacity"], bool)
        or not isinstance(raw["opacity"], int)
        or raw["opacity"] not in range(10, 101, 10)
    ):
        raise _invalid(
            f"element {identifier} opacity is not an accepted visible canvas value."
        )
    _validate_roundness(raw, identifier)


def _validate_style(raw: dict[str, Any], identifier: str) -> None:
    if (
        isinstance(raw["seed"], bool)
        or not isinstance(raw["seed"], int)
        or not 0 <= raw["seed"] < 2**31
    ):
        raise _invalid(f"element {identifier} seed is outside the canvas PRNG range.")
    if not isinstance(raw["strokeColor"], str) or not _COLOR.fullmatch(
        raw["strokeColor"]
    ):
        raise _invalid(f"element {identifier} strokeColor is not a safe color.")
    if not isinstance(raw["backgroundColor"], str) or not _COLOR.fullmatch(
        raw["backgroundColor"]
    ):
        raise _invalid(f"element {identifier} backgroundColor is not a safe color.")
    if raw["fillStyle"] not in {"hachure", "cross-hatch", "solid", "zigzag"} or raw[
        "strokeStyle"
    ] not in {"solid", "dashed", "dotted"}:
        raise _invalid(f"element {identifier} has an unsupported style.")


def _validate_membership(raw: dict[str, Any], identifier: str) -> None:
    if (
        not isinstance(raw["groupIds"], list)
        or any(
            not isinstance(group, str) or not _ID.fullmatch(group)
            for group in raw["groupIds"]
        )
        or len(set(raw["groupIds"])) != len(raw["groupIds"])
    ):
        raise _invalid(f"element {identifier} groupIds must contain unique valid ids.")
    if raw["frameId"] is not None and (
        not isinstance(raw["frameId"], str) or not _ID.fullmatch(raw["frameId"])
    ):
        raise _invalid(f"element {identifier} frameId is invalid.")
    _validate_bound_elements(raw, identifier)
    if "locked" in raw and not isinstance(raw["locked"], bool):
        raise _invalid(f"element {identifier} locked must be boolean.")


def _validate_common(raw: dict[str, Any], index: int, kind: str) -> str:
    unknown = set(raw) - frozenset(_COMMON + _TYPE_FIELDS[kind]) - _TRANSIENT
    if unknown:
        raise _invalid(f"element {index} has unknown field {min(unknown)}.")
    missing = _REQUIRED - set(raw)
    if missing:
        raise _invalid(f"element {index} is missing {min(missing)}.")
    identifier = raw["id"]
    if not isinstance(identifier, str) or not _ID.fullmatch(identifier):
        raise _invalid(f"element {index} has an invalid id.")
    _validate_geometry(raw, identifier)
    _validate_style(raw, identifier)
    _validate_membership(raw, identifier)
    return identifier


def _validate_points(raw: dict[str, Any], identifier: str) -> None:
    points = raw.get("points")
    if (
        not isinstance(points, list)
        or len(points) < 2
        or len(points) > MAX_POINTS_PER_ELEMENT
    ):
        raise _invalid(
            f"element {identifier} points must contain 2..{MAX_POINTS_PER_ELEMENT} points."
        )
    for point_index, point in enumerate(points):
        _point(point, f"element {identifier} point {point_index}")
    if len({tuple(point) for point in points}) < 2:
        raise _invalid(f"element {identifier} points must contain two distinct points.")


def _validate_line(raw: dict[str, Any], identifier: str) -> None:
    _validate_points(raw, identifier)
    if raw.get("lastCommittedPoint") is not None:
        _point(raw["lastCommittedPoint"], f"element {identifier} lastCommittedPoint")
    if "elbowed" in raw and not isinstance(raw["elbowed"], bool):
        raise _invalid(f"element {identifier} elbowed must be boolean.")
    _binding(raw.get("startBinding"), f"element {identifier} startBinding")
    _binding(raw.get("endBinding"), f"element {identifier} endBinding")
    arrowheads = {
        None,
        "arrow",
        "bar",
        "dot",
        "triangle",
        "triangle_outline",
        "circle",
        "circle_outline",
        "diamond",
        "diamond_outline",
        "crowfoot_one",
        "crowfoot_many",
        "crowfoot_one_or_many",
    }
    for key in ("startArrowhead", "endArrowhead"):
        if raw.get(key) not in arrowheads:
            raise _invalid(f"element {identifier} {key} is unsupported.")
    arrowhead_fields = tuple(
        field for field in _TYPE_FIELDS[raw["type"]] if field.endswith("Arrowhead")
    )
    if (
        any(raw.get(field) is not None for field in arrowhead_fields)
        and len({tuple(point) for point in raw["points"]}) < 2
    ):
        raise _invalid(
            f"element {identifier} arrowheads require at least two distinct points."
        )


def _validate_freedraw(raw: dict[str, Any], identifier: str) -> None:
    _validate_points(raw, identifier)
    if raw.get("lastCommittedPoint") is not None:
        _point(raw["lastCommittedPoint"], f"element {identifier} lastCommittedPoint")
    pressures = raw.get("pressures")
    if not isinstance(pressures, list) or len(pressures) not in {0, len(raw["points"])}:
        raise _invalid(f"element {identifier} pressures must be empty or match points.")
    if not isinstance(raw.get("simulatePressure"), bool):
        raise _invalid(f"element {identifier} simulatePressure must be boolean.")
    if raw["simulatePressure"] and pressures:
        raise _invalid(
            f"element {identifier} simulated pressure must use an empty pressures list."
        )
    if not raw["simulatePressure"] and len(pressures) != len(raw["points"]):
        raise _invalid(
            f"element {identifier} captured pressure must match every point."
        )
    for pressure in pressures:
        _number(pressure, f"element {identifier} pressure", sys.float_info.min, 1)


def _validate_canvas_text(value: Any, label: str) -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\r" in value
        or "\t" in value
        or len(value) > 5000
        or _byte_length(value, label) > 20_000
    ):
        raise _invalid(f"{label} is not finalized canvas text.")


def _validate_text(raw: dict[str, Any], identifier: str) -> None:
    text = raw.get("text")
    _validate_canvas_text(text, f"element {identifier} text")
    _number(raw.get("fontSize"), f"element {identifier} fontSize", 1, 512)
    line_heights = {4: 1.25, 5: 1.25, 6: 1.35, 8: 1.15}
    if raw.get("fontFamily") not in line_heights:
        raise _invalid(
            f"element {identifier} fontFamily is not emitted by the canvas picker."
        )
    if raw.get("lineHeight") != line_heights[raw["fontFamily"]]:
        raise _invalid(
            f"element {identifier} lineHeight does not match its canvas font."
        )
    original = raw.get("originalText")
    _validate_canvas_text(original, f"element {identifier} originalText")
    if not isinstance(raw.get("autoResize"), bool):
        raise _invalid(f"element {identifier} autoResize must be boolean.")
    if raw.get("textAlign") not in {"left", "center", "right"} or raw.get(
        "verticalAlign"
    ) not in {"top", "middle", "bottom"}:
        raise _invalid(f"element {identifier} has unsupported text alignment.")
    container = raw.get("containerId")
    if container is not None and (
        not isinstance(container, str) or not _ID.fullmatch(container)
    ):
        raise _invalid(f"element {identifier} containerId is invalid.")


def _validate_frame(raw: dict[str, Any], identifier: str) -> None:
    expected = {
        "strokeColor": "#bbb",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 0,
        "opacity": 100,
        "roundness": None,
    }
    if any(raw[key] != value for key, value in expected.items()):
        raise _invalid(f"element {identifier} frame style is not canonical.")
    name = raw.get("name")
    if name is not None and (
        not isinstance(name, str)
        or len(name) > 500
        or _byte_length(name, f"element {identifier} frame name") > 2000
    ):
        raise _invalid(f"element {identifier} frame name exceeds its limit.")


def _validate_shape(_raw: dict[str, Any], _identifier: str) -> None:
    return


_TYPE_VALIDATORS = {
    "rectangle": _validate_shape,
    "ellipse": _validate_shape,
    "diamond": _validate_shape,
    "frame": _validate_frame,
    "text": _validate_text,
    "line": _validate_line,
    "arrow": _validate_line,
    "freedraw": _validate_freedraw,
}


def _canonical_element(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _invalid(f"element {index} must be an object.")
    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in _TYPES:
        raise _invalid(f"element {index} has an unsupported type.")
    identifier = _validate_common(raw, index, kind)
    _TYPE_VALIDATORS[kind](raw, identifier)
    return {key: raw[key] for key in _COMMON + _TYPE_FIELDS[kind] if key in raw}


def _validate_frame_reference(
    element: dict[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    identifier = element["id"]
    frame_id = element.get("frameId")
    if frame_id is not None and (
        frame_id not in by_id
        or by_id[frame_id]["type"] != "frame"
        or frame_id == identifier
    ):
        raise _invalid(
            f"element {identifier} frame reference does not resolve to another frame."
        )


def _validate_container_reference(
    element: dict[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    identifier = element["id"]
    container_id = element.get("containerId")
    if container_id is None:
        return
    if container_id not in by_id or by_id[container_id]["type"] in {
        "text",
        "freedraw",
        "line",
        "arrow",
    }:
        raise _invalid(f"element {identifier} container reference is invalid.")
    if {"id": identifier, "type": "text"} not in (
        by_id[container_id].get("boundElements") or []
    ):
        raise _invalid(
            f"element {identifier} container reference is not bidirectional."
        )


def _validate_bindings(
    element: dict[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    identifier = element["id"]
    for key in ("startBinding", "endBinding"):
        binding = element.get(key)
        if binding is None:
            continue
        target_id = binding["elementId"]
        if (
            target_id not in by_id
            or target_id == identifier
            or by_id[target_id]["type"] in {"text", "freedraw", "line", "arrow"}
        ):
            raise _invalid(f"element {identifier} binding does not resolve.")
        if {"id": identifier, "type": "arrow"} not in (
            by_id[target_id].get("boundElements") or []
        ):
            raise _invalid(f"element {identifier} binding is not bidirectional.")


def _validate_bound_references(
    element: dict[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    identifier = element["id"]
    for bound in element.get("boundElements") or []:
        target = by_id.get(bound["id"])
        if target is None or target["type"] != bound["type"]:
            raise _invalid(f"element {identifier} bound reference does not resolve.")
        points_back = target.get("containerId") == identifier or any(
            target.get(key, {}).get("elementId") == identifier
            for key in ("startBinding", "endBinding")
            if isinstance(target.get(key), dict)
        )
        if not points_back:
            raise _invalid(
                f"element {identifier} bound reference is not bidirectional."
            )


def _validate_frame_chain(
    element: dict[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    seen = {element["id"]}
    parent = element.get("frameId")
    while parent is not None:
        if parent in seen:
            raise _invalid("frame membership may not cycle.")
        seen.add(parent)
        parent = by_id[parent].get("frameId")


def _references(elements: list[dict[str, Any]]) -> None:
    by_id = {element["id"]: element for element in elements}
    if len(by_id) != len(elements):
        raise _invalid("element ids must be unique.")
    for element in elements:
        _validate_frame_reference(element, by_id)
        _validate_container_reference(element, by_id)
        _validate_bindings(element, by_id)
        _validate_bound_references(element, by_id)
        _validate_frame_chain(element, by_id)


def _rotated(bounds: Bounds, angle: float, center_x: float, center_y: float) -> Bounds:
    if angle == 0:
        return bounds
    points = []
    cosine, sine = math.cos(angle), math.sin(angle)
    for x in (bounds.min_x, bounds.max_x):
        for y in (bounds.min_y, bounds.max_y):
            dx, dy = x - center_x, y - center_y
            points.append(
                (center_x + dx * cosine - dy * sine, center_y + dx * sine + dy * cosine)
            )
    return Bounds(
        min(x for x, _ in points),
        min(y for _, y in points),
        max(x for x, _ in points),
        max(y for _, y in points),
    )


def element_bounds(element: dict[str, Any]) -> Bounds:
    x, y = float(element["x"]), float(element["y"])
    width, height = float(element["width"]), float(element["height"])
    center_x, center_y = x + width / 2, y + height / 2
    if element["type"] in {"line", "arrow", "freedraw"}:
        points = [(x + float(px), y + float(py)) for px, py in element["points"]]
        raw = Bounds(
            min(px for px, _ in points),
            min(py for _, py in points),
            max(px for px, _ in points),
            max(py for _, py in points),
        )
    elif element["type"] == "text":
        lines = element["text"].split("\n")
        width = (
            max((len(line) for line in lines), default=0)
            * float(element["fontSize"])
            * 2.84
        )
        height = len(lines) * float(element["fontSize"]) * float(element["lineHeight"])
        raw = Bounds(x, y, x + width, y + height)
    else:
        raw = Bounds(x, y, x + width, y + height)
        if element["type"] == "frame" and element.get("name"):
            raw = Bounds(
                raw.min_x,
                min(raw.min_y, y - 22),
                max(raw.max_x, x + len(element["name"]) * 16 * 2.84),
                raw.max_y,
            )
    has_arrowhead = any(
        element.get(key) is not None for key in ("startArrowhead", "endArrowhead")
    )
    extra = float(element["strokeWidth"]) / 2 + (
        max(8, float(element["strokeWidth"]) * 4) if has_arrowhead else 0
    )
    raw = Bounds(
        raw.min_x - extra, raw.min_y - extra, raw.max_x + extra, raw.max_y + extra
    )
    return _rotated(raw, float(element["angle"]), center_x, center_y)


def scene_bounds(elements: list[dict[str, Any]]) -> Bounds | None:
    if not elements:
        return None
    bounds = [element_bounds(element) for element in elements]
    return Bounds(
        min(item.min_x for item in bounds),
        min(item.min_y for item in bounds),
        max(item.max_x for item in bounds),
        max(item.max_y for item in bounds),
    )


def _validate_extent(bounds: Bounds | None) -> None:
    if bounds is None:
        return
    width, height = bounds.width + PADDING * 2, bounds.height + PADDING * 2
    if width > MAX_EXTENT or height > MAX_EXTENT:
        raise BoardError(
            413,
            "board_too_large",
            f"board measures {math.ceil(width)} × {math.ceil(height)} CSS pixels including padding; the limit is 4096 × 4096. move or delete the far-away element, then retry.",
        )


def validate_scene(raw: Any) -> tuple[list[dict[str, Any]], Bounds | None]:
    # Slice 3 removes the v1 whole-scene caller and its namespace guard.
    return _validate_scene(raw, legacy=True)


def canonical_scene(raw: Any) -> tuple[list[dict[str, Any]], Bounds | None]:
    return _validate_scene(raw, legacy=False)


def _validate_scene(
    raw: Any, *, legacy: bool
) -> tuple[list[dict[str, Any]], Bounds | None]:
    if not isinstance(raw, list) or len(raw) > MAX_ELEMENTS:
        raise _invalid(f"elements must be a list with at most {MAX_ELEMENTS} entries.")
    try:
        submitted = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode()
    except (UnicodeEncodeError, TypeError, ValueError, RecursionError) as exc:
        raise _invalid("scene must be valid Unicode JSON.") from exc
    if len(submitted) > MAX_SCENE_BYTES:
        raise BoardError(413, "board_too_large", "human scene exceeds the 2 MiB limit.")
    active = []
    for index, element in enumerate(raw):
        if not isinstance(element, dict):
            raise _invalid(f"element {index} must be an object.")
        if legacy:
            if is_reserved_agent_id(element.get("id")):
                raise _invalid(f"element {index} uses the reserved agent namespace.")
            if element.get("fontFamily") == 4 and element.get("type") == "text":
                raise _invalid(
                    f"element {element.get('id')} fontFamily is not emitted by the canvas picker."
                )
        for key in ("version", "versionNonce", "updated"):
            if key in element and (
                isinstance(element[key], bool) or not isinstance(element[key], int)
            ):
                raise _invalid(f"element {index} {key} must be an integer.")
        if "index" in element and not isinstance(element["index"], str):
            raise _invalid(f"element {index} index must be a string.")
        if "isDeleted" in element and not isinstance(element["isDeleted"], bool):
            raise _invalid(f"element {index} isDeleted must be boolean.")
        if element.get("isDeleted") is True:
            if not legacy:
                raise _invalid("use an explicit revision-checked delete.")
        else:
            active.append((index, element))
    elements = [
        _canonical_element(
            element
            if legacy
            else {k: v for k, v in element.items() if k != "customData"},
            index,
        )
        for index, element in active
    ]
    if not legacy:
        for canonical, (_, raw_element) in zip(elements, active, strict=True):
            board = raw_element.get("customData")
            board = board.get("board") if isinstance(board, dict) else None
            if board is not None:
                if not isinstance(board, dict):
                    raise _invalid("customData.board must be an object.")
                metadata = {
                    key: board[key]
                    for key in (
                        "semanticId",
                        "part",
                        "role",
                        "semanticType",
                        "pattern",
                        "layoutGroupId",
                    )
                    if key in board
                }
                if any(
                    not isinstance(value, str) or not _ID.fullmatch(value)
                    for value in metadata.values()
                ):
                    raise _invalid("invalid board element metadata.")
                if metadata:
                    canonical["customData"] = {"board": metadata}
    points = sum(len(element.get("points", ())) for element in elements)
    text_points = sum(
        len(element.get("text", "")) + len(element.get("name", ""))
        for element in elements
    )
    if points > MAX_POINTS or text_points > MAX_TEXT_CODEPOINTS:
        raise BoardError(
            413, "board_too_large", "human scene exceeds the point or text limit."
        )
    _references(elements)
    bounds = scene_bounds(elements)
    _validate_extent(bounds)
    return elements, bounds


def validate_compiled_scene(human: list[dict], compiled: list[dict]) -> None:
    elements = human + [
        _canonical_element(
            {key: value for key, value in element.items() if key != "customData"}, index
        )
        for index, element in enumerate(compiled)
    ]
    _references(elements)
    _validate_extent(scene_bounds(elements))


def relations(element: dict) -> set[str]:
    ids = {ref["id"] for ref in element.get("boundElements") or ()}
    ids.update(element[key] for key in ("frameId", "containerId") if element.get(key))
    ids.update(
        element[key]["elementId"]
        for key in ("startBinding", "endBinding")
        if element.get(key)
    )
    return ids


def closure(seeds: set[str], *scenes: dict[str, dict]) -> set[str]:
    """Follow references in both directions, including old and new membership."""
    edges: dict[str, set[str]] = {}
    memberships: dict[tuple[str, str], set[str]] = {}
    for scene in scenes:
        for identifier, element in scene.items():
            for peer in relations(element):
                edges.setdefault(identifier, set()).add(peer)
                edges.setdefault(peer, set()).add(identifier)
            group = element.get("customData", {}).get("board", {}).get("layoutGroupId")
            for key in [("group", value) for value in element.get("groupIds", ())] + (
                [("layout", group)] if group else []
            ):
                memberships.setdefault(key, set()).add(identifier)
    by_element: dict[str, list[set[str]]] = {}
    for members in memberships.values():
        for identifier in members:
            by_element.setdefault(identifier, []).append(members)
    found = set(seeds)
    pending = list(seeds)
    visited = set()
    while pending:
        identifier = pending.pop()
        peers = set(edges.get(identifier, ()))
        for members in by_element.get(identifier, ()):
            if id(members) not in visited:
                peers.update(members)
                visited.add(id(members))
        new = peers - found
        found.update(new)
        pending.extend(new)
    return found


def unlink_deleted(element: dict, deleted: set[str]) -> dict:
    if not relations(element) & deleted:
        return element
    result = dict(element)
    if result.get("boundElements"):
        result["boundElements"] = [
            ref for ref in result["boundElements"] if ref["id"] not in deleted
        ]
    for key in ("frameId", "containerId"):
        if result.get(key) in deleted:
            result[key] = None
    for key in ("startBinding", "endBinding"):
        if result.get(key) and result[key]["elementId"] in deleted:
            result[key] = None
    return result
