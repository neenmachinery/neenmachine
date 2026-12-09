"""The one owner of the optional `page.json` schema; the nm-pages CLI mirrors these constants."""

import json
import re
from html.parser import HTMLParser
from unicodedata import category

MANIFEST_NAME = "page.json"
MANIFEST_SCHEMA = 1
MAX_MANIFEST_BYTES = 64 * 1024
PAGE_KINDS = ("video", "lesson", "explainer", "interactive", "report")
COVER_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".avif": "image/avif",
}
MAX_TAGS = 12
TAG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"
MAX_TEXT_CHARS = {
    "title": 200,
    "subtitle": 300,
    "author": 100,
    "source_ticket": 64,
}
MAX_INTEGERS = {"duration_sec": 24 * 60 * 60, "reading_time_min": 600}
# Bytes raster_type reads from a cover: enough for an AVIF ftyp box with 12
# compatible brands. The nm-pages CLI (NM-110) mirrors this value.
SNIFF_BYTES = 64
# A flat series: pages that share a slug, ordered by position.
SERIES_KEYS = ("slug", "title", "position")
SERIES_SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,63}$"
MAX_SERIES_POSITION = 999
MANIFEST_KEYS = (
    "schema",
    *MAX_TEXT_CHARS,
    "kind",
    "cover",
    "tags",
    *MAX_INTEGERS,
    "series",
)


class ManifestError(ValueError):
    pass


def _text(key, value, limit):
    if not isinstance(value, str):
        raise ManifestError(f"{key} must be a string")
    value = value.strip()
    if not value:
        raise ManifestError(f"{key} must not be empty")
    if len(value) > limit:
        raise ManifestError(f"{key} must be at most {limit} characters")
    if any(category(char) in {"Cc", "Cf", "Cs"} for char in value):
        raise ManifestError(f"{key} contains control characters")
    return value


def parse_manifest(raw: bytes) -> dict:
    """Return validated fields keyed like MANIFEST_KEYS (without schema); raise ManifestError."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"file exceeds {MAX_MANIFEST_BYTES} bytes")
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise ManifestError("file is not UTF-8") from None
    except json.JSONDecodeError as exc:
        raise ManifestError(
            f"invalid JSON at line {exc.lineno} column {exc.colno}: {exc.msg}"
        ) from None
    except ValueError as exc:  # e.g. an integer over the 4300-digit conversion limit
        raise ManifestError(f"invalid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ManifestError("top level must be an object")
    for key in data:
        if key not in MANIFEST_KEYS:
            raise ManifestError(f"unknown key {key[:64]!r}")
    if type(data.get("schema")) is not int or data["schema"] != MANIFEST_SCHEMA:
        raise ManifestError(f"schema must be {MANIFEST_SCHEMA}")
    fields = {}
    for key, limit in MAX_TEXT_CHARS.items():
        if key in data:
            fields[key] = _text(key, data[key], limit)
    if "kind" in data:
        if data["kind"] not in PAGE_KINDS:
            raise ManifestError(f"kind must be one of {', '.join(PAGE_KINDS)}")
        fields["kind"] = data["kind"]
    if "cover" in data:
        # The file size bounds the length; the exact bundle lookup is the real guard.
        cover = _text("cover", data["cover"], MAX_MANIFEST_BYTES)
        if cover.startswith(("/", "\\")) or any(
            part in {".", ".."} for part in cover.replace("\\", "/").split("/")
        ):
            raise ManifestError("cover must be a relative path inside the bundle")
        if "." + cover.rpartition(".")[2].lower() not in COVER_TYPES:
            raise ManifestError(f"cover must be one of {', '.join(COVER_TYPES)}")
        fields["cover"] = cover
    if "tags" in data:
        tags = data["tags"]
        if not isinstance(tags, list) or len(tags) > MAX_TAGS:
            raise ManifestError(f"tags must be a list of at most {MAX_TAGS} strings")
        normalized = []
        for tag in tags:
            if not isinstance(tag, str):
                raise ManifestError("tags must be strings")
            tag = tag.strip().lower()
            if not re.fullmatch(TAG_PATTERN, tag):
                raise ManifestError(f"tag {tag[:64]!r} must match {TAG_PATTERN}")
            normalized.append(tag)
        fields["tags"] = list(dict.fromkeys(normalized))
    for key, limit in MAX_INTEGERS.items():
        if key in data:
            value = data[key]
            if type(value) is not int or not 0 <= value <= limit:
                raise ManifestError(f"{key} must be an integer from 0 to {limit}")
            fields[key] = value
    if "series" in data:
        series = data["series"]
        if not isinstance(series, dict) or set(series) != set(SERIES_KEYS):
            raise ManifestError(
                f"series must be an object with exactly {', '.join(SERIES_KEYS)}"
            )
        slug, position = series["slug"], series["position"]
        if not isinstance(slug, str) or not re.fullmatch(SERIES_SLUG_PATTERN, slug):
            raise ManifestError(f"series slug must match {SERIES_SLUG_PATTERN}")
        if type(position) is not int or not 1 <= position <= MAX_SERIES_POSITION:
            raise ManifestError(
                f"series position must be an integer from 1 to {MAX_SERIES_POSITION}"
            )
        title = _text("series title", series["title"], MAX_TEXT_CHARS["title"])
        fields["series"] = {"slug": slug, "title": title, "position": position}
    return fields


def raster_type(head: bytes) -> str | None:
    """Content type from the file's magic bytes, or None when it is not a cover raster."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":
        # ftyp box: size, "ftyp", major brand, minor version, compatible brands.
        box = head[: int.from_bytes(head[:4], "big")]
        brands = [box[8:12]] + [box[i : i + 4] for i in range(16, len(box) - 3, 4)]
        if {b"avif", b"avis"} & set(brands):
            return "image/avif"
    return None


# Bytes cut_off reads from the end of a cover.
TAIL_BYTES = 64


def cut_off(tail: bytes, mime: str) -> bool:
    """True when a PNG or JPEG lacks its end marker: a cut-off file still sniffs as an image, but browsers draw it broken."""
    if mime == "image/png":
        return not tail.endswith(b"IEND\xaeB`\x82")
    if mime == "image/jpeg":
        return not tail.rstrip(b"\0").endswith(b"\xff\xd9")
    return False


class _TitleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.inside, self.done, self.svg = [], False, False, 0

    # An SVG <title> names a drawing, not the document, as in browsers.
    def handle_starttag(self, tag, attrs):
        self.svg += tag == "svg"
        self.inside = self.inside or (tag == "title" and not self.done and not self.svg)

    def handle_endtag(self, tag):
        self.svg -= tag == "svg" and self.svg > 0
        if tag == "title" and self.inside:
            self.inside, self.done = False, True

    def handle_data(self, data):
        if self.inside:
            self.parts.append(data)


def html_title(head: bytes) -> str | None:
    """The first <title> text in the start of an HTML file, whitespace collapsed and cut to the title limit."""
    parser = _TitleParser()
    parser.feed(head.decode("utf-8", errors="replace"))
    text = " ".join("".join(parser.parts).split())
    text = "".join(char for char in text if category(char) not in {"Cc", "Cf", "Cs"})
    return text[: MAX_TEXT_CHARS["title"]] or None
