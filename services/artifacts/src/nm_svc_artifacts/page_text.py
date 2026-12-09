"""The searchable text of a page, and the search query: pure functions that never raise."""

import logging
import re
from collections.abc import Iterator
from html import unescape
from html.parser import HTMLParser
from unicodedata import category

_LOG = logging.getLogger(__name__)

MAX_READ_BYTES = 2 * 1024**2  # index.html, and all .vtt files together
MAX_BODY_CHARS = 256 * 1024
MAX_CAPTION_CHARS = 256 * 1024
# Consecutive cues join into one search row until it holds GROUP_CHARS, or until a cue starts
# GROUP_SECONDS after the row's first cue, so a hit's time is never far before its words.
GROUP_CHARS = 240
GROUP_SECONDS = 30
MAX_SECONDS = 86400
MAX_TERMS = 12
# snippet() wraps hits in these; clean() removes them from indexed text so a page cannot forge one.
MARK, END = "\ue000", "\ue001"

_SKIP = frozenset({"title", "script", "style", "template", "noscript"})
_SPACE = re.compile(r"\s+")
_DROP = frozenset({"Cc", "Cf", "Cs"})
_TIMING = re.compile(r"(?:(\d{1,9}):)?([0-5]\d):([0-5]\d)\.\d{3}[ \t]+-->")
# No "<" inside a tag: with many "<" and no ">", [^>]* rescanned to the end from every "<".
_CUE_TAG = re.compile(r"<[^<>]*>")
_BLANK_LINE = re.compile(r"\n[ \t]*\n")
_MARKS = re.compile(f"([{MARK}{END}])")
# A piece the unicode61 tokenizer turns into no token (only punctuation) would empty the AND.
_TOKEN_CHAR = re.compile(r"[^\W_]")


def clean(text: str) -> str:
    """One space between words; no control, format, or surrogate characters; no snippet markers."""
    text = _SPACE.sub(" ", text)
    if not text.isprintable():  # isprintable() is true when there is nothing to drop
        text = "".join(
            c for c in text if c not in (MARK, END) and category(c) not in _DROP
        )
    return _SPACE.sub(" ", text).strip()


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        self.skip += tag in _SKIP
        self.parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        self.parts.append(" ")

    def handle_endtag(self, tag):
        # Never below 0, so a stray end tag cannot hide the text after it.
        self.skip = max(self.skip - (tag in _SKIP), 0)
        self.parts.append(" ")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_text(raw: bytes) -> str:
    """The visible text of index.html, at most MAX_BODY_CHARS; never raises."""
    parser = _Text()
    try:
        parser.feed(raw[:MAX_READ_BYTES].decode("utf-8", errors="replace"))
        parser.close()
    except Exception:  # noqa: BLE001 - a malformed or cut page keeps the text found so far
        _LOG.warning("index.html text extraction stopped early", exc_info=True)
    return clean("".join(parser.parts))[:MAX_BODY_CHARS]


def _cues(raw: bytes) -> Iterator[tuple[int, str]]:
    """(start second, text) of each timed cue in one .vtt file, without tags."""
    text = (
        raw.decode("utf-8-sig", errors="replace")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    for block in _BLANK_LINE.split(text):
        lines = block.strip("\n").split("\n")
        if lines[0].split(maxsplit=1)[:1] in (["NOTE"], ["STYLE"], ["REGION"]):
            continue
        # The WEBVTT header, or a block without a valid timing line, has no match.
        for n, line in enumerate(lines[:2]):
            if timing := _TIMING.match(line):
                hours, minutes, seconds = timing.groups()
                start = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
                yield start, clean(unescape(_CUE_TAG.sub("", " ".join(lines[n + 1 :]))))
                break


def _capped_cues(files: list[bytes]) -> Iterator[tuple[int, int, str]]:
    """(file index, start second, text) of each non-empty cue, MAX_CAPTION_CHARS in total."""
    total = 0
    for index, raw in enumerate(files):
        for start, cue in _cues(raw):
            if cue := cue[: MAX_CAPTION_CHARS - total]:
                total += len(cue)
                yield index, start, cue
            if total >= MAX_CAPTION_CHARS:
                return


def captions(files: list[bytes]) -> list[tuple[int, str]]:
    """(start second, text) groups of cues from .vtt files, MAX_CAPTION_CHARS in total; never raises."""
    groups, cues, file, at = [], [], 0, 0
    try:
        for index, start, cue in _capped_cues(files):
            # A group never spans files, and closes once long enough or before a late cue.
            if cues and (
                index != file
                or start - at > GROUP_SECONDS
                or sum(map(len, cues)) >= GROUP_CHARS
            ):
                groups.append((min(at, MAX_SECONDS), " ".join(cues)))
                cues = []
            if not cues:
                file, at = index, start
            cues.append(cue)
        if cues:
            groups.append((min(at, MAX_SECONDS), " ".join(cues)))
    except Exception:  # noqa: BLE001 - a malformed file keeps the groups found so far
        _LOG.warning("caption extraction stopped early", exc_info=True)
    return groups


def match_query(q: str) -> str | None:
    """An FTS5 query: every word a quoted phrase with a prefix, all required; None if no word."""
    pieces = [p for p in clean(q).split(" ") if _TOKEN_CHAR.search(p)][:MAX_TERMS]
    # Quoting makes FTS5 operators (AND, NEAR, col:, ^, -, *) plain text.
    return " ".join(f'"{p.replace('"', '""')}"*' for p in pieces) or None


def snippet_parts(text: str) -> list[dict]:
    """Split a snippet with MARK/END around hits into plain text parts; tolerates unbalanced marks."""
    parts, hit = [], False
    for piece in _MARKS.split(text):
        if piece in (MARK, END):
            hit = piece == MARK
        elif piece:
            parts.append({"text": piece, "hit": hit})
    return parts
