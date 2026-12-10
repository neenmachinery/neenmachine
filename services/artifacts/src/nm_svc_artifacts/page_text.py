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
# At most this many characters (about one line of a phone card) come before a snippet's first
# hit, so a long unbroken word before it cannot push the hit out of view.
SNIPPET_LEAD = 40

_SKIP = frozenset({"title", "script", "style", "template", "noscript"})
_SPACE = re.compile(r"\s+")
_DROP = frozenset({"Cc", "Cf", "Cs"})
# Zero-width joiner and non-joiner build one grapheme (an emoji family, an Indic conjunct): kept
# between two characters, dropped anywhere else like the other format characters.
_JOINERS = frozenset("\u200c\u200d")
_LOOSE_JOINERS = re.compile("(?:^|(?<= ))[\u200c\u200d]+|[\u200c\u200d]+(?=$| )")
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
            c
            for c in text
            if c in _JOINERS or (c not in (MARK, END) and category(c) not in _DROP)
        )
        text = _LOOSE_JOINERS.sub("", _SPACE.sub(" ", text).strip())
    return _SPACE.sub(" ", text).strip()


class _Text(HTMLParser):
    def __init__(self, title):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0
        self.title = title
        self.h1 = None  # the parts index where the open <h1> starts

    def handle_starttag(self, tag, attrs):
        self.skip += tag in _SKIP
        self.parts.append(" ")
        if tag == "h1" and self.h1 is None:
            self.h1 = len(self.parts)

    def handle_startendtag(self, tag, attrs):
        self.parts.append(" ")

    def handle_endtag(self, tag):
        # Never below 0, so a stray end tag cannot hide the text after it.
        self.skip = max(self.skip - (tag in _SKIP), 0)
        if tag == "h1" and self.h1 is not None:
            # A heading that repeats the page title is already the title row: the snippet
            # would show it under the title once more.
            if _key("".join(self.parts[self.h1 :])) == self.title:
                del self.parts[self.h1 :]
            self.h1 = None
        self.parts.append(" ")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _key(text: str) -> str:
    return clean(text).casefold()


def html_text(raw: bytes, title: str = "") -> str:
    """The visible text of index.html without an <h1> that repeats the title, at most
    MAX_BODY_CHARS; never raises."""
    parser = _Text(_key(title))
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


def _continues(char: str, before: str) -> bool:
    """Whether char belongs to the grapheme of the character before it."""
    return (
        category(char)[0] == "M"
        or char in _JOINERS
        or before in _JOINERS
        or "\U0001f3fb" <= char <= "\U0001f3ff"  # emoji skin tone
    )


def _lead(text: str) -> str:
    """Cut the text before the first hit to SNIPPET_LEAD characters, from a word start when one
    is near, else from a grapheme start, after an ellipsis."""
    lead, mark, rest = text.partition(MARK)
    if not mark or len(lead) <= SNIPPET_LEAD:
        return text
    start = len(lead) - (SNIPPET_LEAD - 1)
    word = lead.find(" ", start, start + SNIPPET_LEAD // 2)
    if word >= 0:
        start = word + 1
    else:
        while start < len(lead) and _continues(lead[start], lead[start - 1]):
            start += 1
    return f"…{lead[start:]}{mark}{rest}"


def snippet_parts(text: str) -> list[dict]:
    """Split a snippet with MARK/END around hits into plain text parts; tolerates unbalanced marks."""
    parts, hit = [], False
    text = _lead(text)
    for piece in _MARKS.split(text):
        if piece in (MARK, END):
            hit = piece == MARK
        elif piece:
            parts.append({"text": piece, "hit": hit})
    return parts
