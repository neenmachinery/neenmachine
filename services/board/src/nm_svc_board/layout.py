"""Bounded subprocess bridge to the board compositor."""

import json
import os
import shutil
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path
from typing import Any

from .model import BoardError
from .scene import element_bounds, validate_compiled_scene

_MAX_OUTPUT = 4 * 1024 * 1024


def local_layout(
    board_id: str,
    document: dict[str, Any],
    human: list[dict],
    previous: dict | None = None,
) -> dict[str, Any]:
    if not document["items"]:
        return {"anchor": None, "items": [], "bounds": None}
    result = _invoke(
        "boardV1LayoutCli",
        {
            "document": document,
            "boardId": board_id,
            "context": compose_context(
                human, [previous["x"], previous["y"]] if previous else None
            ),
        },
    )
    try:
        _validate_layout(document, result)
        validate_compiled_scene(human, result["elements"])
    except (KeyError, TypeError, ValueError) as exc:
        raise _invalid_output() from exc
    return result


def compose_context(elements, previous=None):
    neighbors = []
    for element in elements:
        bounds = element_bounds(element)
        neighbors.append(
            {
                **element,
                "x": bounds.min_x,
                "y": bounds.min_y,
                "width": bounds.width,
                "height": bounds.height,
            }
        )
    return {"neighbors": neighbors, "previous": previous}


def compose_cluster(request, context):
    return _invoke("boardLayoutCli", {"request": request, "context": context})


def _invalid_output():
    return BoardError(
        503,
        "layout_unavailable",
        "board layout returned invalid geometry; retry shortly.",
    )


def _invoke(entry, value):
    bun = shutil.which("bun")
    if bun is None:
        raise BoardError(
            503, "layout_unavailable", "board layout is unavailable; retry shortly."
        )
    repo = Path(__file__).resolve().parents[4]
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) > _MAX_OUTPUT:
        raise BoardError(
            413, "board_too_large", "board layout input exceeds the 4 MiB limit."
        )
    try:
        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            process = subprocess.Popen(
                [bun, f"web/src/{entry}.ts"],
                cwd=repo,
                env={"PATH": os.environ.get("PATH", "")},
                stdin=subprocess.PIPE,
                stdout=stdout_file,
                stderr=stderr_file,
            )
            try:
                process.communicate(payload, timeout=3)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.communicate()
                raise BoardError(
                    503, "layout_unavailable", "board layout timed out; retry shortly."
                ) from exc
            stdout_size, stderr_size = stdout_file.tell(), stderr_file.tell()
            stdout_file.seek(0)
            stdout = stdout_file.read(_MAX_OUTPUT + 1)
    except OSError as exc:
        raise BoardError(
            503, "layout_unavailable", "board layout failed; retry shortly."
        ) from exc
    if process.returncode or stdout_size > _MAX_OUTPUT or stderr_size > 64 * 1024:
        raise BoardError(
            503, "layout_unavailable", "board layout failed; retry shortly."
        )
    try:
        layout = json.loads(stdout)
        if "quality" in layout:
            raise BoardError(
                422,
                "layout_quality_failed",
                "candidate did not meet the board visual-quality gate",
                fields=layout["quality"],
            )
        if not isinstance(layout, dict):
            raise TypeError("expected layout result")
    except (ValueError, KeyError, TypeError) as exc:
        raise _invalid_output() from exc
    return layout


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_layout_item(item: dict[str, Any]) -> None:
    if any(not _integer(item[key]) for key in ("x", "y", "width", "height")):
        raise ValueError("layout number")
    if item["width"] < 0 or item["height"] < 0:
        raise ValueError("negative layout size")
    if "points" in item and any(
        not isinstance(point, list)
        or len(point) != 2
        or any(not _integer(value) for value in point)
        for point in item["points"]
    ):
        raise ValueError("layout points")


def _geometry_bounds(items: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "min_x": min(item["x"] for item in items),
        "min_y": min(item["y"] for item in items),
        "max_x": max(item["x"] + item["width"] for item in items),
        "max_y": max(item["y"] + item["height"] for item in items),
    }


def _validate_layout_bounds(
    bounds: Any, items: list[dict[str, Any]], *, empty: bool
) -> None:
    if empty:
        if bounds is not None:
            raise ValueError("empty layout bounds")
        return
    if not isinstance(bounds, dict) or set(bounds) != {
        "min_x",
        "min_y",
        "max_x",
        "max_y",
    }:
        raise ValueError("layout bounds")
    if any(not _integer(value) for value in bounds.values()):
        raise ValueError("layout bounds numbers")
    if bounds != _geometry_bounds(items):
        raise ValueError("layout bounds differ from item geometry")


def _validate_layout(document: dict[str, Any], layout: dict[str, Any]) -> None:
    expected = [(item["id"], item["kind"]) for item in document["items"]]
    items = layout["items"]
    if [(item["id"], item["kind"]) for item in items] != expected:
        raise ValueError("layout items differ")
    for item in items:
        _validate_layout_item(item)
    _validate_layout_bounds(layout["bounds"], items, empty=not expected)


def canonical_ids(elements, board_id: str, request: dict, occupied: set[str]):
    """Translate compositor-local IDs, including every canonical reference."""
    namespace = request["id"]
    kinds = {item["id"]: item["kind"] for item in request["items"]}
    names = {}
    for element in elements:
        local = element["id"]
        suffix = 0
        while True:
            value = sha256(
                f"{board_id}\0{namespace}\0{local}\0{suffix}".encode()
            ).hexdigest()[:40]
            identifier = f"e_{value}"
            if identifier not in occupied:
                break
            suffix += 1
        names[local] = identifier
        occupied.add(identifier)
    out = []
    for element in elements:
        element = dict(element, id=names[element["id"]], locked=False)
        metadata = element["customData"]["board"]
        element["customData"] = {
            "board": {
                **metadata,
                "semanticType": kinds[metadata["semanticId"]],
                "pattern": request["pattern"],
            }
        }
        element["groupIds"] = [
            "g_" + sha256(f"{board_id}\0{namespace}\0{g}".encode()).hexdigest()[:40]
            for g in element["groupIds"]
        ]
        element["boundElements"] = [
            dict(ref, id=names[ref["id"]]) for ref in element["boundElements"] or ()
        ]
        for key in ("frameId", "containerId"):
            if element.get(key):
                element[key] = names[element[key]]
        for key in ("startBinding", "endBinding"):
            if element.get(key):
                element[key] = dict(
                    element[key], elementId=names[element[key]["elementId"]]
                )
        out.append(element)
    return out
