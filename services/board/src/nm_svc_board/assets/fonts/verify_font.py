"""Verify and regenerate the pinned Noto Sans raster manifest with stdlib only."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path

FONT_SHA256 = "478c558ea716033cd60c03438f628dfa75694dcf6b5f6d505a2f05fd2b4f3823"
LICENSE_SHA256 = "cee9892f9f0cc8fe882c9e9537ee6a89621d86ee7ceaf70b02e2b2b1c25c061a"
FAMILY_NAME = "Noto Sans"


def u16(data: bytes, offset: int) -> int:
    return struct.unpack_from(">H", data, offset)[0]


def u32(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def tables(data: bytes) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for index in range(u16(data, 4)):
        offset = 12 + index * 16
        tag = data[offset : offset + 4].decode("ascii")
        table_offset, length = u32(data, offset + 8), u32(data, offset + 12)
        if table_offset + length > len(data):
            raise ValueError(f"table {tag} extends beyond the font")
        result[tag] = data[table_offset : table_offset + length]
    return result


def family_names(name: bytes) -> set[str]:
    names: set[str] = set()
    count, strings = u16(name, 2), u16(name, 4)
    for index in range(count):
        offset = 6 + index * 12
        platform, name_id = u16(name, offset), u16(name, offset + 6)
        length, position = u16(name, offset + 8), u16(name, offset + 10)
        if name_id not in (1, 16) or strings + position + length > len(name):
            continue
        raw = name[strings + position : strings + position + length]
        try:
            names.add(raw.decode("utf-16-be" if platform in (0, 3) else "mac_roman"))
        except UnicodeDecodeError:
            pass
    return names


def cmap_scalars(cmap: bytes) -> set[int]:
    scalars: set[int] = set()
    for index in range(u16(cmap, 2)):
        subtable = u32(cmap, 4 + index * 8 + 4)
        if subtable + 2 > len(cmap):
            raise ValueError("cmap subtable extends beyond the table")
        format_ = u16(cmap, subtable)
        if format_ == 12:
            length, groups = u32(cmap, subtable + 4), u32(cmap, subtable + 12)
            if subtable + length > len(cmap) or 16 + groups * 12 > length:
                raise ValueError("invalid cmap format 12")
            for group in range(groups):
                start = u32(cmap, subtable + 16 + group * 12)
                end = u32(cmap, subtable + 20 + group * 12)
                start_glyph = u32(cmap, subtable + 24 + group * 12)
                if start > end or end > 0x10FFFF:
                    raise ValueError("invalid cmap scalar range")
                scalars.update(
                    value
                    for value in range(start, end + 1)
                    if start_glyph + value - start != 0
                )
        elif format_ == 4:
            length = u16(cmap, subtable + 2)
            if subtable + length > len(cmap):
                raise ValueError("invalid cmap format 4")
            segment_count = u16(cmap, subtable + 6) // 2
            ends = subtable + 14
            starts = ends + segment_count * 2 + 2
            deltas = starts + segment_count * 2
            range_offsets = deltas + segment_count * 2
            for segment in range(segment_count):
                start, end = (
                    u16(cmap, starts + segment * 2),
                    u16(cmap, ends + segment * 2),
                )
                delta, range_offset = (
                    u16(cmap, deltas + segment * 2),
                    u16(cmap, range_offsets + segment * 2),
                )
                for value in range(start, min(end, 0xFFFE) + 1):
                    if range_offset == 0:
                        glyph = (value + delta) & 0xFFFF
                    else:
                        glyph_offset = (
                            range_offsets
                            + segment * 2
                            + range_offset
                            + (value - start) * 2
                        )
                        glyph = (
                            u16(cmap, glyph_offset)
                            if glyph_offset + 2 <= subtable + length
                            else 0
                        )
                        if glyph:
                            glyph = (glyph + delta) & 0xFFFF
                    if glyph:
                        scalars.add(value)
    return scalars


def coalesce(values: set[int]) -> list[list[int]]:
    ranges: list[list[int]] = []
    for value in sorted(values):
        if ranges and value == ranges[-1][1] + 1:
            ranges[-1][1] = value
        else:
            ranges.append([value, value])
    return ranges


def build_manifest(font_path: Path, license_path: Path) -> dict[str, object]:
    font = font_path.read_bytes()
    license_bytes = license_path.read_bytes()
    if hashlib.sha256(font).hexdigest() != FONT_SHA256:
        raise ValueError("font checksum mismatch")
    if hashlib.sha256(license_bytes).hexdigest() != LICENSE_SHA256:
        raise ValueError("license checksum mismatch")
    table = tables(font)
    if FAMILY_NAME not in family_names(table["name"]):
        raise ValueError("font family mismatch")
    scalars = cmap_scalars(table["cmap"])
    if 0xFFFD not in scalars:
        raise ValueError("font cmap is missing U+FFFD")
    number_of_metrics = u16(table["hhea"], 34)
    if number_of_metrics < 1 or number_of_metrics * 4 > len(table["hmtx"]):
        raise ValueError("invalid horizontal metrics")
    advances = [u16(table["hmtx"], index * 4) for index in range(number_of_metrics)]
    return {
        "family_name": FAMILY_NAME,
        "font_sha256": FONT_SHA256,
        "license_sha256": LICENSE_SHA256,
        "units_per_em": u16(table["head"], 18),
        "maximum_horizontal_advance": max(advances),
        "replacement_character": "U+FFFD",
        "cmap_ranges": coalesce(scalars),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    manifest_path = root / "NotoSans-Regular-v2.015.metrics.json"
    actual = build_manifest(root / "NotoSans-Regular-v2.015.ttf", root / "OFL.txt")
    encoded = json.dumps(actual, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    if args.write:
        manifest_path.write_text(encoded, encoding="utf-8")
    elif manifest_path.read_text(encoding="utf-8") != encoded:
        raise SystemExit("font metrics manifest does not match the pinned font")
    print(
        f"verified Noto Sans v2.015: {len(actual['cmap_ranges'])} cmap ranges, U+FFFD present"
    )


if __name__ == "__main__":
    main()
