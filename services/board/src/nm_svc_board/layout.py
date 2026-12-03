"""Bounded ELK subprocess and server-owned semantic placement."""

import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .model import BoardError
from .scene import Bounds, scene_bounds

_MAX_OUTPUT = 4 * 1024 * 1024


def local_layout(document: dict[str, Any]) -> dict[str, Any]:
    bun = shutil.which("bun")
    if bun is None:
        raise BoardError(
            503, "layout_unavailable", "board layout is unavailable; retry shortly."
        )
    repo = Path(__file__).resolve().parents[4]
    payload = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()
    try:
        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            process = subprocess.Popen(
                [bun, "web/src/boardLayoutCli.ts"],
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
        _validate_layout(document, layout)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise BoardError(
            503,
            "layout_unavailable",
            "board layout returned invalid geometry; retry shortly.",
        ) from exc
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


def place(
    layout: dict[str, Any], human_elements: list[dict], prior_anchor: dict | None
) -> dict[str, Any]:
    if not layout["items"]:
        return {"anchor": None, "items": [], "bounds": None}
    human = scene_bounds(human_elements)
    anchor = prior_anchor
    if anchor is None:
        anchor = (
            {
                "x": math.ceil((human.max_x + 256) / 32) * 32,
                "y": math.floor(human.min_y / 32) * 32,
            }
            if human
            else {"x": 0, "y": 0}
        )
    items = []
    for item in layout["items"]:
        placed = {
            **item,
            "local_x": item["x"],
            "local_y": item["y"],
            "x": item["x"] + anchor["x"],
            "y": item["y"] + anchor["y"],
        }
        if "points" in item:
            placed["local_points"] = item["points"]
            placed["points"] = [
                [x + anchor["x"], y + anchor["y"]] for x, y in item["points"]
            ]
        items.append(placed)
    bounds = layout["bounds"]
    final = {
        "min_x": bounds["min_x"] + anchor["x"],
        "min_y": bounds["min_y"] + anchor["y"],
        "max_x": bounds["max_x"] + anchor["x"],
        "max_y": bounds["max_y"] + anchor["y"],
    }
    return {
        "anchor": anchor,
        "local_bounds": bounds,
        "items": items,
        "bounds": final,
    }


def semantic_bounds(layout: dict[str, Any]) -> Bounds | None:
    value = layout.get("bounds")
    return (
        Bounds(value["min_x"], value["min_y"], value["max_x"], value["max_y"])
        if value
        else None
    )
