"""Bounded bridge to the v1 adapter over the board compositor."""

import json
import os
import shutil
import subprocess
import tempfile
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
    neighbors = []
    for element in human:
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
    bun = shutil.which("bun")
    if bun is None:
        raise BoardError(
            503, "layout_unavailable", "board layout is unavailable; retry shortly."
        )
    repo = Path(__file__).resolve().parents[4]
    payload = json.dumps(
        {
            "document": document,
            "boardId": board_id,
            "context": {
                "neighbors": neighbors,
                "previous": [previous["x"], previous["y"]] if previous else None,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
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
        if "quality" in layout:
            raise BoardError(
                422,
                "layout_quality_failed",
                "candidate did not meet the board visual-quality gate",
                fields=layout["quality"],
            )
        _validate_layout(document, layout)
        validate_compiled_scene(human, layout["elements"])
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
