# /// script
# requires-python = ">=3.11"
# dependencies = ["fonttools==4.69.1", "brotli==1.2.1"]
# ///
"""Make the first-use subset of Ioskeley Mono and write both unicode-ranges into the CSS.

Run from the repo root: `uv run web/scripts/subset-fonts.py`. The output is byte-for-byte
the same for the same full fonts and the pinned fontTools and Brotli versions.

Each weight gets two @font-face rules of one family: the `-ui` subset with SUBSET as its
unicode-range, and the full file with the rest of the font's own characters and MARKS.
The browser loads the full file only for a character outside FIRST_USE (or a mark).
"""

import pathlib
import re
import unicodedata

from fontTools import subset
from fontTools.ttLib import TTFont

WEB = pathlib.Path(__file__).resolve().parents[1]
FONT_DIRS = (WEB / "src/assets/fonts", WEB / "kit/v2/fonts")
STYLESHEETS = (WEB / "src/app.css", WEB / "kit/v2/nm-page.css")
WEIGHTS = ("Regular", "Medium")

# Latin-1, Latin Extended-A and -B, precomposed Latin Extended Additional, the UI
# punctuation, arrows, math operators, keyboard symbols, box drawing, shapes, and checks.
FIRST_USE = (
    "U+0000-024F, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0385, U+1E00-1EFF, U+1FC1, U+1FED, "
    "U+2000-206F, U+2074, U+20AC, U+2122, U+2190-21FF, U+2200-22FF, U+2318, U+2325, U+232B, "
    "U+238B, U+23CE, U+2500-257F, U+25A0-25FF, U+2713-2717"
)
# Combining marks are in both faces. The browser shapes a base and its marks with one face
# only, so a mark must be in the face of its base: decomposed "e\u0301" in the subset,
# Cyrillic or Greek with a stress mark in the full file. The shaper composes a base and a
# mark to the precomposed (NFC) glyph when the face has it, so every precomposed character with a
# FIRST_USE base must be in FIRST_USE too (check_compositions).
MARKS = "U+0300-036F, U+1AB0-1AFF, U+1DC0-1DFF, U+20D0-20FF"
SUBSET = f"{FIRST_USE}, {MARKS}"
# The rest-range joins two runs of font characters when at most this many code points
# lie between them, none of them in FIRST_USE. The font has no glyph for a joined code point,
# so the only cost is a load of the full file when one is shown. It keeps the CSS short.
JOIN_GAP = 32


def codepoints(ranges: str) -> set[int]:
    points = set()
    for part in ranges.split(","):
        first, _, last = part.strip().removeprefix("U+").partition("-")
        points.update(range(int(first, 16), int(last or first, 16) + 1))
    return points


def css_range(runs: list[list[int]]) -> str:
    return ", ".join(f"U+{a:04X}" if a == b else f"U+{a:04X}-{b:04X}" for a, b in runs)


def rest_range(full: pathlib.Path, first_use: set[int]) -> str:
    runs: list[list[int]] = []
    for point in sorted(set(TTFont(full).getBestCmap()) - first_use):
        if (
            runs
            and point - runs[-1][1] <= JOIN_GAP
            and first_use.isdisjoint(range(runs[-1][1] + 1, point))
        ):
            runs[-1][1] = point
        else:
            runs.append([point, point])
    return css_range(runs)


def check_compositions(
    full: pathlib.Path, first_use: set[int], marks: set[int]
) -> None:
    missing = [
        point
        for point in sorted(set(TTFont(full).getBestCmap()) - first_use)
        if ord((nfd := unicodedata.normalize("NFD", chr(point)))[0]) in first_use
        and unicodedata.normalize("NFC", nfd) == chr(point)
        and all(ord(mark) in marks for mark in nfd[1:])
    ]
    if missing:
        raise SystemExit(
            f"add to FIRST_USE (composes from its base): {css_range([[p, p] for p in missing])}"
        )


def make_subset(full: pathlib.Path, out: pathlib.Path) -> None:
    options = subset.Options()
    options.layout_features = ["*"]
    options.flavor = "woff2"
    # Keep the post table glyph names: without them (format 3) text anti-aliases differently.
    options.glyph_names = True
    font = subset.load_font(str(full), options)
    subsetter = subset.Subsetter(options)
    subsetter.populate(unicodes=sorted(codepoints(SUBSET)))
    subsetter.subset(font)
    subset.save_font(font, str(out), options)


def write_ranges(sheet: pathlib.Path, rest: dict[str, str]) -> None:
    def face(match: re.Match[str]) -> str:
        rule = match.group(0)
        weight, ui = re.search(r"IoskeleyMono-(\w+?)(-ui)?\.woff2", rule).groups()
        value = SUBSET if ui else rest[weight]
        return re.sub(r"unicode-range:[^;]*;", f"unicode-range: {value};", rule)

    text = sheet.read_text()
    sheet.write_text(re.sub(r"@font-face\s*{[^}]*IoskeleyMono[^}]*}", face, text))


def main() -> None:
    source = FONT_DIRS[0]
    rest = {}
    for weight in WEIGHTS:
        full = source / f"IoskeleyMono-{weight}.woff2"
        for directory in FONT_DIRS:
            if (directory / full.name).read_bytes() != full.read_bytes():
                raise SystemExit(f"{directory / full.name} differs from {full}")
        check_compositions(full, codepoints(FIRST_USE), codepoints(MARKS))
        out = source / f"IoskeleyMono-{weight}-ui.woff2"
        make_subset(full, out)
        for directory in FONT_DIRS[1:]:
            (directory / out.name).write_bytes(out.read_bytes())
        rest[weight] = rest_range(full, codepoints(FIRST_USE))
        print(f"{out.name}: {out.stat().st_size} bytes (full {full.stat().st_size})")
    for sheet in STYLESHEETS:
        write_ranges(sheet, rest)


if __name__ == "__main__":
    main()
