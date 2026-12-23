"""Filename parsing, exact Jellyfin matching, and safe Jellyfin library target naming.

Pure domain logic with no filesystem or network side effects.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from .discovery import SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS
from .jellyfin import JellyfinMovieMatch, JellyfinSearchResult
from .model import is_safe_library_component

MIN_MOVIE_YEAR = 1888
MAX_TITLE_CHARS = 255
MAX_COMPONENT_BYTES = 255
MAX_SUBTITLE_SUFFIX_BYTES = 64
MAX_SUBTITLE_SUFFIX_SEGMENTS = 4

# Explicit safe allowlist of single-token technical release tags (case-insensitive).
RELEASE_TAG_ALLOWLIST: frozenset[str] = frozenset(
    {
        # Resolutions
        "480p",
        "576p",
        "720p",
        "1080p",
        "1080i",
        "2160p",
        "4k",
        "uhd",
        # Sources
        "bluray",
        "blu-ray",
        "bdrip",
        "brrip",
        "webrip",
        "web-dl",
        "webdl",
        "hdtv",
        "dvdrip",
        "dvd",
        "remux",
        "hdrip",
        "uhdrip",
        # Video codecs & dynamic range
        "x264",
        "x265",
        "h264",
        "h265",
        "hevc",
        "avc",
        "av1",
        "xvid",
        "divx",
        "mpeg2",
        "vc1",
        "vc-1",
        "10bit",
        "8bit",
        "hdr",
        "hdr10",
        "hdr10+",
        "hdr10plus",
        "dovi",
        "sdr",
        # Audio codecs & channels
        "aac",
        "aac2",
        "aac5",
        "ac3",
        "eac3",
        "ddp",
        "dd5",
        "ddp5",
        "dts",
        "dts-hd",
        "dtshd",
        "dts-x",
        "truehd",
        "atmos",
        "flac",
        "mp3",
        "opus",
        "lpcm",
        "pcm",
        # Release qualifiers
        "proper",
        "repack",
        "remastered",
        "uncut",
        "unrated",
        "extended",
        "dubbed",
        "subbed",
        "dual-audio",
    }
)

# Multi-token technical sequences when separated by dots/spaces (longest checked first).
MULTI_TOKEN_RELEASE_TAGS: tuple[tuple[str, ...], ...] = (
    ("dts", "hd", "ma"),
    ("dts-hd", "ma"),
    ("dts", "hd"),
    ("ddp", "5", "1"),
    ("dd", "5", "1"),
    ("dd", "2", "0"),
    ("ddp", "2", "0"),
    ("aac", "5", "1"),
    ("aac", "2", "0"),
    ("ddp5", "1"),
    ("ddp7", "1"),
    ("ddp2", "0"),
    ("dd5", "1"),
    ("dd2", "0"),
    ("aac5", "1"),
    ("aac2", "0"),
    ("dts5", "1"),
    ("web", "dl"),
    ("blu", "ray"),
    ("h", "264"),
    ("h", "265"),
    ("5", "1"),
    ("7", "1"),
    ("2", "0"),
)

# Explicit year forms: (YYYY), [YYYY], .YYYY. (or .YYYY at stem end), or ' YYYY ' (or ' YYYY' at stem end).
# Uses lookarounds on delimiters so adjacent tokens like 'Movie.1999.2001' match each plausible form.
_EXPLICIT_YEAR_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s._-]))\((?P<paren>\d{4})\)(?=$|[\s._-])"
    r"|(?:(?<=^)|(?<=[\s._-]))\[(?P<bracket>\d{4})\](?=$|[\s._-])"
    r"|(?<=\.)(?P<dot>\d{4})(?=\.|$)"
    r"|(?<= )(?P<space>\d{4})(?= |$)"
)

_SUBTITLE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_MATCH_APOSTROPHE_RE = re.compile(r"['’`]")
_MATCH_PUNCT_RE = re.compile(r"[\s:;\-–—._,/!?()\[\]{}\"+]+")
_BRACKET_TAG_RE = re.compile(r"\([^()\[\]]+\)|\[[^()\[\]]+\]")


@dataclass(frozen=True, slots=True)
class ParsedFilename:
    """Parsed title and year from a movie filename."""

    title: str | None
    year: int | None
    normalized_match_title: str | None
    has_unrecognized_trailing: bool = False


@dataclass(frozen=True, slots=True)
class LibraryMemberTarget:
    """Destination filename for one group member inside `Movies/<folder>/`."""

    source_basename: str
    dest_basename: str


@dataclass(frozen=True, slots=True)
class LibraryTargetPlan:
    """Generated Jellyfin library naming for a matched movie and its companion subtitles."""

    normalized_title: str
    year: int
    folder_name: str
    target_dir_relpath: str
    target_relpath: str
    video_dest_basename: str
    members: tuple[LibraryMemberTarget, ...]


@dataclass(frozen=True, slots=True)
class MatchOutcome:
    """Result of evaluating a parsed filename against Jellyfin local metadata search."""

    matched: bool
    match: JellyfinMovieMatch | None = None
    review_reason: str | None = None


def _default_current_year() -> int:
    return datetime.now(UTC).year


def _strip_known_extension(filename: str) -> str:
    dot = filename.rfind(".")
    if dot > 0:
        ext = filename[dot:].lower()
        if ext in VIDEO_EXTENSIONS or ext in SUBTITLE_EXTENSIONS:
            return filename[:dot]
    return filename


def _is_unsafe_char(ch: str) -> bool:
    code = ord(ch)
    if code < 32 or code == 127 or 0xD800 <= code <= 0xDFFF:
        return True
    return unicodedata.category(ch) in ("Cc", "Cf", "Cs")


def _strip_trailing_bracket_tags(text: str) -> str:
    """Strip trailing `[...]` or `(...)` groups when every token inside is an allowlisted tag."""
    working = text.rstrip(" ._-")
    while True:
        match = re.search(r"(?:^|[\s._-])([\[(][^\]()]+[\])])$", working)
        if match is None:
            break
        inner = match.group(1)[1:-1]
        tokens = _tokenize_for_tags(inner)
        if not tokens or not _all_tokens_are_release_tags(tokens):
            break
        working = working[: match.start()].rstrip(" ._-")
    return working


def _tokenize_for_tags(text: str) -> list[str]:
    cleaned = text.replace("_", " ")
    # Treat dots as separators inside tag inspection (handles H.264, 5.1, WEB.DL).
    cleaned = re.sub(r"[.\s]+", " ", cleaned).strip()
    return [stripped for tok in cleaned.split(" ") if (stripped := tok.strip("-"))]


def _is_allowlisted_bare_tail(segment: str) -> bool:
    if any(ch in "()[]" for ch in segment):
        return False
    tokens = _tokenize_for_tags(segment)
    return not tokens or _all_tokens_are_release_tags(tokens)


def _is_allowlisted_post_year_tail(tail: str) -> bool:
    """Return True iff `tail` consists exclusively of separators and allowlisted tags."""
    if not tail:
        return True
    pos = 0
    for match in _BRACKET_TAG_RE.finditer(tail):
        if not _is_allowlisted_bare_tail(tail[pos : match.start()]):
            return False
        inner_tokens = _tokenize_for_tags(match.group(0)[1:-1])
        if not inner_tokens or not _all_tokens_are_release_tags(inner_tokens):
            return False
        pos = match.end()
    return _is_allowlisted_bare_tail(tail[pos:])


def _all_tokens_are_release_tags(tokens: Sequence[str]) -> bool:
    idx = 0
    lowered = [tok.lower() for tok in tokens]
    while idx < len(lowered):
        matched_multi = False
        for seq in MULTI_TOKEN_RELEASE_TAGS:
            end = idx + len(seq)
            if end <= len(lowered) and tuple(lowered[idx:end]) == seq:
                idx = end
                matched_multi = True
                break
        if matched_multi:
            continue
        if lowered[idx] in RELEASE_TAG_ALLOWLIST:
            idx += 1
            continue
        return False
    return True


def _strip_trailing_release_tags(tokens: list[str]) -> list[str]:
    result = list(tokens)
    while result:
        matched_multi = False
        for seq in MULTI_TOKEN_RELEASE_TAGS:
            n = len(seq)
            if len(result) >= n and tuple(tok.lower() for tok in result[-n:]) == seq:
                del result[-n:]
                matched_multi = True
                break
        if matched_multi:
            continue
        if result[-1].lower() in RELEASE_TAG_ALLOWLIST:
            result.pop()
            continue
        break
    return result


def _is_dotted_release_tag_cluster(token: str) -> bool:
    if "." not in token:
        return False
    parts = [part for part in token.split(".") if part]
    return bool(parts) and _all_tokens_are_release_tags(parts)


def _clean_title_segment(raw_segment: str) -> str | None:
    if not raw_segment or any(_is_unsafe_char(ch) for ch in raw_segment):
        return None
    working = _strip_trailing_bracket_tags(raw_segment).replace("_", " ").strip()
    if not working:
        return None

    if " " not in working:
        tokens = _strip_trailing_release_tags(
            [tok for tok in working.split(".") if tok]
        )
    else:
        tokens = working.split()
        while tokens and _is_dotted_release_tag_cluster(tokens[-1]):
            tokens.pop()
        tokens = _strip_trailing_release_tags(tokens)

    candidate = re.sub(r"\s+", " ", " ".join(tokens)).strip(" -_.")
    if not candidate:
        return None
    return candidate[:MAX_TITLE_CHARS].rstrip() or None


def normalize_match_title(title: str) -> str:
    """Normalize Unicode, case, apostrophes, and punctuation for exact title matching."""
    nfc = unicodedata.normalize("NFC", title)
    if any(_is_unsafe_char(ch) for ch in nfc):
        return ""
    folded = nfc.casefold()
    folded = _MATCH_APOSTROPHE_RE.sub("", folded)
    folded = _MATCH_PUNCT_RE.sub(" ", folded).strip()
    return folded


def _find_rightmost_plausible_year(
    stem: str, *, max_year: int
) -> tuple[re.Match[str] | None, int | None]:
    best_match: re.Match[str] | None = None
    best_year: int | None = None
    for match in _EXPLICIT_YEAR_RE.finditer(stem):
        year_text = (
            match.group("paren")
            or match.group("bracket")
            or match.group("dot")
            or match.group("space")
        )
        assert year_text is not None
        year_val = int(year_text, 10)
        if MIN_MOVIE_YEAR <= year_val <= max_year:
            best_match = match
            best_year = year_val
    return best_match, best_year


def parse_movie_filename(
    filename: str,
    *,
    current_year: int | None = None,
) -> ParsedFilename:
    """Parse movie title and rightmost plausible explicit year (1888..current_year+1)."""
    ref_year = _default_current_year() if current_year is None else current_year
    stem = unicodedata.normalize("NFC", _strip_known_extension(filename))
    if not stem or any(_is_unsafe_char(ch) for ch in stem):
        return ParsedFilename(title=None, year=None, normalized_match_title=None)

    best_match, best_year = _find_rightmost_plausible_year(stem, max_year=ref_year + 1)

    has_unrecognized_trailing = False
    if best_match is None:
        title = _clean_title_segment(stem)
    else:
        pre_title = _clean_title_segment(stem[: best_match.start()])
        if pre_title is None:
            return ParsedFilename(
                title=None, year=best_year, normalized_match_title=None
            )
        post_year = stem[best_match.end() :]
        if _is_allowlisted_post_year_tail(post_year):
            title = pre_title
        else:
            post_title = _clean_title_segment(post_year) or post_year.strip()
            combined = f"{pre_title} {post_title}" if post_title else pre_title
            title = combined[:MAX_TITLE_CHARS].rstrip() or pre_title
            has_unrecognized_trailing = True

    norm = normalize_match_title(title) if title is not None else None
    if not norm:
        return ParsedFilename(title=None, year=best_year, normalized_match_title=None)
    return ParsedFilename(
        title=title,
        year=best_year,
        normalized_match_title=norm,
        has_unrecognized_trailing=has_unrecognized_trailing,
    )


def decide_jellyfin_match(
    parsed: ParsedFilename,
    search_result: JellyfinSearchResult,
) -> MatchOutcome:
    """Apply C1 auto-match rule: strictly one exact normalized title+year result."""
    if not parsed.title or not parsed.normalized_match_title:
        return MatchOutcome(matched=False, review_reason="title_missing")
    if parsed.year is None:
        return MatchOutcome(matched=False, review_reason="year_missing")
    if not search_result.ok:
        return MatchOutcome(matched=False, review_reason="metadata_unavailable")
    if parsed.has_unrecognized_trailing:
        return MatchOutcome(matched=False, review_reason="no_match")

    exact_matches = [
        item
        for item in search_result.items
        if item.year == parsed.year
        and normalize_match_title(item.title) == parsed.normalized_match_title
    ]
    if not exact_matches:
        return MatchOutcome(matched=False, review_reason="no_match")
    if len(exact_matches) > 1:
        return MatchOutcome(matched=False, review_reason="ambiguous_match")
    return MatchOutcome(matched=True, match=exact_matches[0], review_reason=None)


def extract_subtitle_suffix(video_stem: str, subtitle_stem: str) -> str | None:
    """Extract and validate a safe companion subtitle suffix (e.g. '' or '.en.forced').

    Returns `None` if the subtitle stem does not match `video_stem` / `video_stem.`
    or if the suffix contains unsafe characters, empty segments, traversal, or
    exceeds length/segment caps.
    """
    v_nfc = unicodedata.normalize("NFC", video_stem)
    s_nfc = unicodedata.normalize("NFC", subtitle_stem)
    v_fold = v_nfc.casefold()
    s_fold = s_nfc.casefold()

    if s_fold == v_fold:
        return ""
    if not s_fold.startswith(f"{v_fold}."):
        return None

    # Slice after the matching NFC video stem length; fall back if casefold changed length.
    if (
        s_nfc[: len(v_nfc)].casefold() == v_fold
        and s_nfc[len(v_nfc) : len(v_nfc) + 1] == "."
    ):
        raw_suffix = s_nfc[len(v_nfc) :]
    else:
        return None

    if any(_is_unsafe_char(ch) for ch in raw_suffix):
        return None
    if len(raw_suffix.encode("utf-8")) > MAX_SUBTITLE_SUFFIX_BYTES:
        return None
    if "/" in raw_suffix or "\\" in raw_suffix:
        return None

    segments = raw_suffix[1:].split(".")
    if not segments or len(segments) > MAX_SUBTITLE_SUFFIX_SEGMENTS:
        return None
    for seg in segments:
        if seg in {"", ".", ".."} or _SUBTITLE_SEGMENT_RE.fullmatch(seg) is None:
            return None
    return "." + ".".join(segments)


def _cap_utf8_title(title: str, *, max_bytes: int) -> str | None:
    if max_bytes <= 0:
        return None
    if len(title.encode("utf-8")) <= max_bytes:
        return title
    chars: list[str] = []
    used = 0
    for ch in title:
        ch_bytes = len(ch.encode("utf-8"))
        if used + ch_bytes > max_bytes:
            break
        chars.append(ch)
        used += ch_bytes
    capped = "".join(chars).rstrip(" .")
    if not capped or capped in {".", ".."} or capped.startswith("."):
        return None
    return capped


def validate_and_normalize_library_title(title: str) -> str | None:
    """Normalize Unicode and reject unsafe library title strings (separators/controls/dots)."""
    if not isinstance(title, str):
        return None
    nfc = unicodedata.normalize("NFC", title)
    if any(_is_unsafe_char(ch) for ch in nfc):
        return None
    if "/" in nfc or "\\" in nfc:
        return None
    collapsed = re.sub(r"\s+", " ", nfc).strip()
    if not collapsed or collapsed in {".", ".."} or collapsed.startswith("."):
        return None
    return collapsed


def build_library_target(
    *,
    title: str,
    year: int,
    video_basename: str,
    subtitle_basenames: Sequence[str] = (),
    current_year: int | None = None,
) -> tuple[LibraryTargetPlan | None, str | None]:
    """Generate `Movies/Title (Year)/Title (Year).ext` and companion subtitle target names.

    Normalizes Unicode to NFC, rejects unsafe names/suffixes, caps components to
    fit within 255 UTF-8 bytes (and 255 chars for `normalized_title`), and checks
    case-insensitive destination uniqueness across all group members.
    """
    ref_year = _default_current_year() if current_year is None else current_year
    if type(year) is not int or not (MIN_MOVIE_YEAR <= year <= ref_year + 1):
        return None, "year_missing"

    clean_title = validate_and_normalize_library_title(title)
    if clean_title is None:
        return None, "title_missing"

    video_dot = video_basename.rfind(".")
    if video_dot <= 0 or video_dot == len(video_basename) - 1:
        return None, "name_collision"
    video_stem = video_basename[:video_dot]
    video_ext = video_basename[video_dot:].lower()
    if video_ext not in VIDEO_EXTENSIONS:
        return None, "name_collision"

    sub_specs: list[tuple[str, str, str]] = []
    max_tail_bytes = len(video_ext.encode("utf-8"))
    for sub_name in sorted(subtitle_basenames):
        sub_dot = sub_name.rfind(".")
        if sub_dot <= 0 or sub_dot == len(sub_name) - 1:
            return None, "name_collision"
        sub_stem = sub_name[:sub_dot]
        sub_ext = sub_name[sub_dot:].lower()
        if sub_ext not in SUBTITLE_EXTENSIONS:
            return None, "name_collision"
        suffix = extract_subtitle_suffix(video_stem, sub_stem)
        if suffix is None:
            return None, "name_collision"
        tail = f"{suffix}{sub_ext}"
        max_tail_bytes = max(max_tail_bytes, len(tail.encode("utf-8")))
        sub_specs.append((sub_name, suffix, sub_ext))

    year_tag = f" ({year})"
    year_tag_bytes = len(year_tag.encode("utf-8"))
    title_byte_budget = MAX_COMPONENT_BYTES - year_tag_bytes - max_tail_bytes
    capped_title = _cap_utf8_title(clean_title, max_bytes=title_byte_budget)
    if capped_title is None:
        return None, "name_collision"
    if len(capped_title) > MAX_TITLE_CHARS:
        capped_title = capped_title[:MAX_TITLE_CHARS].rstrip(" .")
        if (
            not capped_title
            or capped_title in {".", ".."}
            or capped_title.startswith(".")
        ):
            return None, "name_collision"

    folder_name = f"{capped_title}{year_tag}"
    if len(
        folder_name.encode("utf-8")
    ) > MAX_COMPONENT_BYTES or not is_safe_library_component(folder_name):
        return None, "name_collision"

    video_dest = f"{folder_name}{video_ext}"
    if not is_safe_library_component(video_dest):
        return None, "name_collision"
    members: list[LibraryMemberTarget] = [
        LibraryMemberTarget(source_basename=video_basename, dest_basename=video_dest)
    ]
    seen_dests: set[str] = {video_dest.casefold()}

    for sub_name, suffix, sub_ext in sub_specs:
        sub_dest = f"{folder_name}{suffix}{sub_ext}"
        if len(
            sub_dest.encode("utf-8")
        ) > MAX_COMPONENT_BYTES or not is_safe_library_component(sub_dest):
            return None, "name_collision"
        dest_key = sub_dest.casefold()
        if dest_key in seen_dests:
            return None, "name_collision"
        seen_dests.add(dest_key)
        members.append(
            LibraryMemberTarget(source_basename=sub_name, dest_basename=sub_dest)
        )

    members.sort(key=lambda m: m.source_basename)
    target_dir = f"Movies/{folder_name}"
    target_relpath = f"{target_dir}/{video_dest}"
    return (
        LibraryTargetPlan(
            normalized_title=capped_title,
            year=year,
            folder_name=folder_name,
            target_dir_relpath=target_dir,
            target_relpath=target_relpath,
            video_dest_basename=video_dest,
            members=tuple(members),
        ),
        None,
    )
