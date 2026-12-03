"""Safe internal SVG and bounded pinned-font PNG rendering."""

import hashlib
import json
import math
import os
import shutil
import struct
import subprocess
import tempfile
from functools import lru_cache
from html import escape
from pathlib import Path
from typing import Any

from .model import BoardError
from .scene import PADDING, Bounds, scene_bounds

_FONT_SHA256 = "478c558ea716033cd60c03438f628dfa75694dcf6b5f6d505a2f05fd2b4f3823"
_LICENSE_SHA256 = "cee9892f9f0cc8fe882c9e9537ee6a89621d86ee7ceaf70b02e2b2b1c25c061a"
_MANIFEST_SHA256 = "86dfff1c0dec715e405c5daeb37136e8a68405002b65f7fd1a16ec8167dae023"
_PNG = b"\x89PNG\r\n\x1a\n"
_MAX_SVG = 4 * 1024 * 1024
_MAX_STDOUT = 6 * 1024 * 1024
_MAX_PNG = 5 * 1024 * 1024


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


def _render_text(value: str) -> str:
    ranges = font_manifest()["cmap_ranges"]
    output = []
    for character in value.replace("\t", "    "):
        scalar = ord(character)
        output.append(
            character
            if scalar == 10 or scalar >= 32 and _supported(scalar, ranges)
            else "\ufffd"
        )
    return "".join(output)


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
        "detail": f"image replaced {count} unsupported {'character' if count == 1 else 'characters'}; read exact text in structure_text and human_summary.text_content",
        "code_points": [f"U+{value:04X}" for value in unique[:32]],
        "replacement_count": count,
    }
    if len(unique) > 32:
        warning["code_point_count"] = len(unique)
    return [warning]


def _stroke(element: dict[str, Any]) -> str:
    dash = {
        "solid": "",
        "dashed": ' stroke-dasharray="12 8"',
        "dotted": ' stroke-dasharray="2 6"',
    }[element["strokeStyle"]]
    return f'stroke="{element["strokeColor"]}" stroke-width="{element["strokeWidth"]}"{dash} opacity="{element["opacity"] / 100:g}"'


def _fill(element: dict[str, Any]) -> str:
    return (
        "none"
        if element["backgroundColor"] == "transparent"
        else element["backgroundColor"]
    )


def _transform(element: dict[str, Any]) -> str:
    if not element["angle"]:
        return ""
    cx = element["x"] + element["width"] / 2
    cy = element["y"] + element["height"] / 2
    return f' transform="rotate({math.degrees(element["angle"]):g} {cx:g} {cy:g})"'


def _arrowhead(
    kind: str,
    endpoint: tuple[float, float],
    adjacent: tuple[float, float],
    position: str,
    element: dict[str, Any],
) -> str:
    x, y = endpoint
    angle = math.degrees(math.atan2(y - adjacent[1], x - adjacent[0]))
    size = max(8.0, float(element["strokeWidth"]) * 4)
    half = size / 2
    stroke = element["strokeColor"]
    stroke_width = max(1.0, float(element["strokeWidth"]))
    attributes = (
        f'data-arrowhead="{position}-{kind}" transform="translate({x:g} {y:g}) '
        f'rotate({angle:g})" stroke="{stroke}" stroke-width="{stroke_width:g}" '
        'stroke-linecap="round" stroke-linejoin="round"'
    )
    if kind == "arrow":
        shape = (
            f'<path d="M {-size:g},{-half:g} L 0,0 L {-size:g},{half:g}" fill="none"/>'
        )
    elif kind == "bar":
        shape = f'<path d="M 0,{-half:g} L 0,{half:g}" fill="none"/>'
    elif kind == "crowfoot_one":
        shape = f'<path d="M {-size:g},{-half:g} L {-size:g},{half:g}" fill="none"/>'
    elif kind == "dot":
        shape = f'<circle cx="{-half:g}" cy="0" r="{half:g}" fill="{stroke}"/>'
    elif kind in {"triangle", "triangle_outline"}:
        fill = stroke if kind == "triangle" else "none"
        shape = f'<polygon points="0,0 {-size:g},{-half:g} {-size:g},{half:g}" fill="{fill}"/>'
    elif kind in {"circle", "circle_outline"}:
        fill = stroke if kind == "circle" else "none"
        shape = f'<circle cx="{-half:g}" cy="0" r="{half:g}" fill="{fill}"/>'
    elif kind in {"diamond", "diamond_outline"}:
        fill = stroke if kind == "diamond" else "none"
        shape = f'<polygon points="0,0 {-half:g},{-half:g} {-size:g},0 {-half:g},{half:g}" fill="{fill}"/>'
    else:
        many = f"M 0,0 L {-size:g},{-half:g} M 0,0 L {-size:g},0 M 0,0 L {-size:g},{half:g}"
        one = (
            f" M {-size:g},{-half:g} L {-size:g},{half:g}"
            if kind == "crowfoot_one_or_many"
            else ""
        )
        shape = f'<path d="{many}{one}" fill="none"/>'
    return f"<g {attributes}>{shape}</g>"


def _polyline(element: dict[str, Any]) -> str:
    absolute = [(element["x"] + x, element["y"] + y) for x, y in element["points"]]
    points = " ".join(f"{x:g},{y:g}" for x, y in absolute)
    output = [
        f"<g{_transform(element)}>",
        f'<polyline points="{points}" fill="none" {_stroke(element)} stroke-linecap="round" stroke-linejoin="round"/>',
    ]
    if len(absolute) == 1:
        x, y = absolute[0]
        radius = element["strokeWidth"] / 2
        if element.get("pressures"):
            radius = max(0.5, element["strokeWidth"] * element["pressures"][0])
        output.append(
            f'<ellipse cx="{x:g}" cy="{y:g}" rx="{radius:g}" ry="{radius:g}" fill="{element["strokeColor"]}" opacity="{element["opacity"] / 100:g}"/>'
        )
    if len(absolute) > 1 and element["type"] == "freedraw" and element.get("pressures"):
        for (x, y), pressure in zip(absolute, element["pressures"], strict=True):
            radius = max(0.5, element["strokeWidth"] * pressure)
            output.append(
                f'<ellipse cx="{x:g}" cy="{y:g}" rx="{radius:g}" ry="{radius:g}" fill="{element["strokeColor"]}"/>'
            )
    if len(absolute) > 1:
        for key, endpoint, adjacent, position in (
            ("startArrowhead", absolute[0], absolute[1], "start"),
            ("endArrowhead", absolute[-1], absolute[-2], "end"),
        ):
            if element.get(key) is not None:
                output.append(
                    _arrowhead(element[key], endpoint, adjacent, position, element)
                )
    output.append("</g>")
    return "".join(output)


def _text_nodes(element: dict[str, Any]) -> list[str]:
    lines = element["text"].split("\n")
    size = element["fontSize"]
    line_height = size * element["lineHeight"]
    return [
        f'<text x="{element["x"]:g}" y="{element["y"] + size + index * line_height:g}" font-family="Noto Sans" font-size="{size:g}" fill="{element["strokeColor"]}" opacity="{element["opacity"] / 100:g}"{_transform(element)}>{escape(_render_text(line), quote=False)}</text>'
        for index, line in enumerate(lines)
    ]


def internal_svg(elements: list[dict[str, Any]]) -> tuple[str, int, int]:
    bounds = scene_bounds(elements) or Bounds(0, 0, 1, 1)
    min_x, min_y = bounds.min_x - PADDING, bounds.min_y - PADDING
    css_width = max(1.0, bounds.width + 2 * PADDING)
    css_height = max(1.0, bounds.height + 2 * PADDING)
    scale = min(2.0, 2048 / css_width, 2048 / css_height)
    if scale < 0.5:
        raise BoardError(
            413,
            "board_too_large",
            f"board measures {math.ceil(css_width)} × {math.ceil(css_height)} CSS pixels including padding; the minimum render scale is 0.5.",
        )
    width, height = (
        max(1, math.ceil(css_width * scale)),
        max(1, math.ceil(css_height * scale)),
    )
    body = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="{min_x:g} {min_y:g} {css_width:g} {css_height:g}">',
        f'<rect x="{min_x:g}" y="{min_y:g}" width="{css_width:g}" height="{css_height:g}" fill="white"/>',
    ]
    for element in elements:
        kind = element["type"]
        transform = _transform(element)
        if kind in {"line", "arrow", "freedraw"}:
            body.append(_polyline(element))
        elif kind == "text":
            body.extend(_text_nodes(element))
        elif kind == "ellipse":
            body.append(
                f'<ellipse cx="{element["x"] + element["width"] / 2:g}" cy="{element["y"] + element["height"] / 2:g}" rx="{element["width"] / 2:g}" ry="{element["height"] / 2:g}" fill="{_fill(element)}" {_stroke(element)}{transform}/>'
            )
        elif kind == "diamond":
            x, y, w, h = element["x"], element["y"], element["width"], element["height"]
            points = f"{x + w / 2:g},{y:g} {x + w:g},{y + h / 2:g} {x + w / 2:g},{y + h:g} {x:g},{y + h / 2:g}"
            body.append(
                f'<polygon points="{points}" fill="{_fill(element)}" {_stroke(element)}{transform}/>'
            )
        else:
            body.append(
                f'<rect x="{element["x"]:g}" y="{element["y"]:g}" width="{element["width"]:g}" height="{element["height"]:g}" fill="{_fill(element)}" {_stroke(element)}{transform}/>'
            )
            if kind == "frame" and element.get("name"):
                body.append(
                    f'<text x="{element["x"]:g}" y="{element["y"] - 6:g}" font-family="Noto Sans" font-size="16" fill="#1f2023">{escape(_render_text(element["name"]), quote=False)}</text>'
                )
    body.append(
        '<text x="-100000" y="-100000" font-family="Noto Sans" font-size="1" fill="white"> </text></svg>'
    )
    svg = "".join(body)
    if len(svg.encode()) > _MAX_SVG:
        raise BoardError(
            413, "board_too_large", "internal board SVG exceeds the 4 MiB render limit."
        )
    return svg, width, height


def render_png(elements: list[dict[str, Any]]) -> tuple[bytes, list[dict[str, Any]]]:
    svg, width, height = internal_svg(elements)
    bun = shutil.which("bun")
    if bun is None:
        raise BoardError(
            503, "render_unavailable", "board renderer is unavailable; retry shortly."
        )
    repo = Path(__file__).resolve().parents[4]
    payload = json.dumps(
        {
            "svg": svg,
            "width": width,
            "height": height,
            "font_path": str(_assets() / "NotoSans-Regular-v2.015.ttf"),
        },
        separators=(",", ":"),
    ).encode()
    try:
        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            process = subprocess.Popen(
                [bun, "web/src/boardRasterCli.ts"],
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
    except (struct.error, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise BoardError(
            503,
            "render_unavailable",
            "board renderer returned invalid output; retry shortly.",
        ) from exc
    if (actual_width, actual_height) != (width, height) or not isinstance(
        raster_warnings, list
    ):
        raise BoardError(
            503,
            "render_unavailable",
            "board renderer diagnostics did not match the document; retry shortly.",
        )
    return stdout, image_warnings(elements)
