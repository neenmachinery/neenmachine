"""Bounded Excalidraw export and pinned-font PNG rendering."""

import hashlib
import json
import math
import os
import shutil
import struct
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any

from .model import BoardError
from .scene import PADDING, scene_bounds

_FONT_SHA256 = "478c558ea716033cd60c03438f628dfa75694dcf6b5f6d505a2f05fd2b4f3823"
_LICENSE_SHA256 = "cee9892f9f0cc8fe882c9e9537ee6a89621d86ee7ceaf70b02e2b2b1c25c061a"
_MANIFEST_SHA256 = "86dfff1c0dec715e405c5daeb37136e8a68405002b65f7fd1a16ec8167dae023"
_PNG = b"\x89PNG\r\n\x1a\n"
_MAX_INPUT = 4 * 1024 * 1024
_MAX_STDOUT = 6 * 1024 * 1024
_MAX_PNG = 5 * 1024 * 1024
_SCALES = (2.0, 1.0, 0.5)


def _assets() -> Path:
    return Path(__file__).with_name("assets") / "fonts"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@lru_cache(maxsize=1)
def font_manifest() -> dict[str, Any]:
    directory = _assets()
    font = directory / "NotoSans-Regular-v2.015.ttf"
    license_file = directory / "OFL.txt"
    manifest_file = directory / "NotoSans-Regular-v2.015.metrics.json"
    try:
        if (_digest(font), _digest(license_file), _digest(manifest_file)) != (
            _FONT_SHA256,
            _LICENSE_SHA256,
            _MANIFEST_SHA256,
        ):
            raise ValueError("checksum mismatch")
        manifest = json.loads(manifest_file.read_text())
        if (
            manifest["family_name"] != "Noto Sans"
            or manifest["font_sha256"] != _FONT_SHA256
            or manifest["license_sha256"] != _LICENSE_SHA256
            or manifest["replacement_character"] != "U+FFFD"
            or manifest["maximum_horizontal_advance"] != 2840
            or manifest["units_per_em"] != 1000
        ):
            raise ValueError("manifest facts mismatch")
        ranges = manifest["cmap_ranges"]
        previous = -1
        for start, end in ranges:
            if not (
                isinstance(start, int)
                and isinstance(end, int)
                and 0 <= start <= end <= 0x10FFFF
                and start > previous
            ):
                raise ValueError("invalid cmap ranges")
            previous = end
        if not _supported(0xFFFD, ranges):
            raise ValueError("replacement glyph missing")
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("pinned board font assets failed verification") from exc
    return manifest


def _supported(scalar: int, ranges: list[list[int]]) -> bool:
    low, high = 0, len(ranges) - 1
    while low <= high:
        middle = (low + high) // 2
        start, end = ranges[middle]
        if scalar < start:
            high = middle - 1
        elif scalar > end:
            low = middle + 1
        else:
            return True
    return False


def image_warnings(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranges = font_manifest()["cmap_ranges"]
    unsupported = []
    for element in elements:
        value = (
            element.get("text")
            if element["type"] == "text"
            else element.get("name")
            if element["type"] == "frame"
            else None
        )
        if value is None:
            continue
        for character in value.replace("\t", "    "):
            scalar = ord(character)
            if scalar != 10 and (not _supported(scalar, ranges) or scalar < 32):
                unsupported.append(scalar)
    if not unsupported:
        return []
    unique = sorted(set(unsupported))
    count = len(unsupported)
    warning: dict[str, Any] = {
        "code": "unsupported_glyphs",
        "detail": f"image replaced {count} unsupported {'character' if count == 1 else 'characters'}; read exact text in the board element manifest",
        "code_points": [f"U+{value:04X}" for value in unique[:32]],
        "replacement_count": count,
    }
    if len(unique) > 32:
        warning["code_point_count"] = len(unique)
    return [warning]


def _render_scale(elements: list[dict[str, Any]], requested: float | None) -> float:
    bounds = scene_bounds(elements)
    css_width = (bounds.width if bounds else 1) + 2 * PADDING
    css_height = (bounds.height if bounds else 1) + 2 * PADDING
    candidates = (requested,) if requested is not None else _SCALES
    for scale in candidates:
        if scale not in _SCALES:
            raise ValueError("render scale must be 0.5, 1, or 2")
        width, height = math.ceil(css_width * scale), math.ceil(css_height * scale)
        if width <= 2048 and height <= 2048 and width * height <= 4_194_304:
            return scale
    raise BoardError(
        413,
        "board_too_large",
        f"board measures {math.ceil(css_width)} × {math.ceil(css_height)} CSS pixels including padding; the minimum render scale is 0.5.",
    )


def render_png(
    elements: list[dict[str, Any]],
    *,
    scale: float | None = None,
    check_candidate: bool = False,
    candidate_ids: list[str] | None = None,
) -> tuple[bytes, list[dict[str, Any]]]:
    check_candidate = check_candidate or bool(candidate_ids)
    export_scale = _render_scale(elements, scale)
    bun = shutil.which("bun")
    if bun is None:
        raise BoardError(
            503, "render_unavailable", "board renderer is unavailable; retry shortly."
        )
    repo = Path(__file__).resolve().parents[4]
    payload = json.dumps(
        {
            "elements": elements,
            "font_path": str(_assets() / "NotoSans-Regular-v2.015.ttf"),
            "scale": export_scale,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    if len(payload) > _MAX_INPUT:
        raise BoardError(
            413, "board_too_large", "board render input exceeds the 4 MiB limit."
        )
    try:
        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            process = subprocess.Popen(
                [
                    bun,
                    "web/src/boardRasterCli.ts",
                    *(["check-candidate"] if check_candidate else []),
                    *([json.dumps(candidate_ids)] if candidate_ids else []),
                ],
                cwd=repo,
                env={"PATH": os.environ.get("PATH", "")},
                stdin=subprocess.PIPE,
                stdout=stdout_file,
                stderr=stderr_file,
            )
            try:
                process.communicate(payload, timeout=5)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.communicate()
                raise BoardError(
                    503,
                    "render_unavailable",
                    "board rendering timed out; retry shortly.",
                ) from exc
            stdout_size, stderr_size = stdout_file.tell(), stderr_file.tell()
            stdout_file.seek(0)
            stderr_file.seek(0)
            stdout = stdout_file.read(_MAX_STDOUT + 1)
            stderr = stderr_file.read(64 * 1024 + 1)
    except OSError as exc:
        raise BoardError(
            503, "render_unavailable", "board renderer could not start; retry shortly."
        ) from exc
    if check_candidate and not stdout and process.returncode == 0:
        try:
            diagnostics = json.loads(stderr)
        except (ValueError, UnicodeError):
            diagnostics = {}
        if isinstance(diagnostics, dict) and "quality" in diagnostics:
            raise BoardError(
                422,
                "layout_quality_failed",
                "candidate text spills outside its owning shape",
                fields=diagnostics["quality"],
            )
    if (
        process.returncode != 0
        or stdout_size > _MAX_STDOUT
        or stderr_size > 64 * 1024
        or len(stdout) > _MAX_PNG
        or not stdout.startswith(_PNG)
    ):
        raise BoardError(
            503, "render_unavailable", "board renderer failed; retry shortly."
        )
    try:
        actual_width, actual_height = struct.unpack(">II", stdout[16:24])
        diagnostics = json.loads(stderr)
        raster_warnings = diagnostics["warnings"]
        reported_size = diagnostics["width"], diagnostics["height"]
    except (struct.error, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise BoardError(
            503,
            "render_unavailable",
            "board renderer returned invalid output; retry shortly.",
        ) from exc
    if (
        (actual_width, actual_height) != reported_size
        or actual_width > 2048
        or actual_height > 2048
        or actual_width * actual_height > 4_194_304
        or not isinstance(raster_warnings, list)
        or raster_warnings != image_warnings(elements)
    ):
        raise BoardError(
            503,
            "render_unavailable",
            "board renderer diagnostics did not match the document; retry shortly.",
        )
    return stdout, raster_warnings
