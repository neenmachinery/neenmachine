"""Exact normalized all-word blind-index tokenization, ranking, and snippets (NM-268 R1).

Policy contract:
- Normalization applies invisible-character stripping, NFKC, Unicode case-folding,
  NFKD decomposition, combining-mark (diacritic) removal, alphanumeric word
  splitting, and filtering against one fixed documented `STOP_WORDS` set.
- Blind indexing computes `HMAC-SHA-256(index_key, normalized_term)` via
  `VaultCipher.blind_term_digest` over searchable public metadata plus OCR text
  (never `original_filename` or raw secrets).
- Search is strictly exact all-word matching: no prefix, fuzzy, stemming,
  semantic, or arbitrary substring expansion.
- Leakage profile (documented by design): the `document_terms` table reveals
  per-document term equality, unique-term counts, and repeated query-term
  patterns to an attacker who possesses `documents.db` without the vault key,
  while concealing plaintext terms, snippets, and metadata.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .errors import DomainValidationError
from .vault import VaultCipher

MAX_QUERY_CHARS = 256
MAX_QUERY_TERMS = 16
MAX_TERM_CHARS = 128
MAX_INDEXED_TERMS_PER_DOC = 20_000
MAX_SEARCH_CANDIDATES = 1_000
MAX_SNIPPET_CHARS = 240

SnippetSource = Literal["text", "metadata"]

# One fixed, documented stop-word set (normalized ASCII).
# Covers high-frequency English/French function words and single-letter Latin
# elisions (d', l', 's, a, i) while keeping short domain terms searchable
# (e.g. "id", "t4", "w2", "bc", "on", "qc", "no", "us").
STOP_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "d",
        "i",
        "l",
        "s",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "au",
        "aux",
        "de",
        "des",
        "du",
        "en",
        "et",
        "la",
        "le",
        "les",
        "ou",
        "par",
        "pour",
        "sur",
        "un",
        "une",
    }
)


@dataclass(frozen=True, slots=True)
class TokenSpan:
    """One normalized token mapped back to its source character offsets (redacted repr)."""

    token: str
    start: int
    end: int

    def __repr__(self) -> str:
        return f"TokenSpan(start={self.start}, end={self.end})"

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class SearchSnippet:
    """Bounded plain-text search snippet with strict redacted repr/str."""

    text: str
    source: SnippetSource
    phrase_match: bool
    matched_terms: tuple[str, ...]
    truncated_start: bool
    truncated_end: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "source": self.source,
            "phrase_match": self.phrase_match,
            "matched_terms": list(self.matched_terms),
            "truncated_start": self.truncated_start,
            "truncated_end": self.truncated_end,
        }

    def __repr__(self) -> str:
        return (
            f"SearchSnippet(source={self.source!r}, chars={len(self.text)}, "
            f"phrase_match={self.phrase_match}, terms={len(self.matched_terms)})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class CandidateMatch:
    """Verified search candidate ranking tuple and bounded snippet (redacted repr)."""

    rank_key: tuple[int, int, int, int]
    snippet: SearchSnippet

    def __repr__(self) -> str:
        return f"CandidateMatch(rank={self.rank_key!r}, snippet={self.snippet!r})"

    __str__ = __repr__


def _is_format_char(ch: str) -> bool:
    return unicodedata.category(ch) == "Cf"


def _is_raw_word_char(ch: str) -> bool:
    return ch.isalnum() or unicodedata.category(ch) in {"Cf", "Mn"}


def _trim_format_edges(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and _is_format_char(text[start]):
        start += 1
    while end > start and _is_format_char(text[end - 1]):
        end -= 1
    return start, end


def _iter_raw_word_spans(text: str) -> Iterator[tuple[str, int, int]]:
    """Yield raw word spans keeping combining marks and format characters attached."""
    n = len(text)
    idx = 0
    while idx < n:
        while idx < n and not _is_raw_word_char(text[idx]):
            idx += 1
        if idx >= n:
            break
        start = idx
        while idx < n and _is_raw_word_char(text[idx]):
            idx += 1
        trimmed_start, trimmed_end = _trim_format_edges(text, start, idx)
        if trimmed_start < trimmed_end:
            yield text[trimmed_start:trimmed_end], trimmed_start, trimmed_end


def _split_alnum_runs(text: str) -> tuple[str, ...]:
    runs: list[str] = []
    start: int | None = None
    for idx, ch in enumerate(text):
        if ch.isalnum():
            if start is None:
                start = idx
        elif start is not None:
            runs.append(text[start:idx])
            start = None
    if start is not None:
        runs.append(text[start:])
    return tuple(runs)


def normalize_token(raw: str) -> tuple[str, ...]:
    """Normalize one raw word span via NFKC, case-fold, diacritic strip, and alnum split."""
    cleaned = "".join(ch for ch in raw if not _is_format_char(ch))
    if not cleaned:
        return ()
    folded = unicodedata.normalize("NFKC", cleaned).casefold()
    decomposed = unicodedata.normalize("NFKD", folded)
    stripped = "".join(ch for ch in decomposed if unicodedata.combining(ch) == 0)
    return _split_alnum_runs(stripped)


def tokenize_with_spans(
    text: str,
    *,
    include_stop_words: bool = False,
) -> list[TokenSpan]:
    """Tokenize text into normalized non-stop tokens with original char offsets."""
    spans: list[TokenSpan] = []
    for raw_word, start, end in _iter_raw_word_spans(text):
        for token in normalize_token(raw_word):
            if not token or len(token) > MAX_TERM_CHARS:
                continue
            if not include_stop_words and token in STOP_WORDS:
                continue
            spans.append(TokenSpan(token=token, start=start, end=end))
    return spans


def tokenize_terms(text: str) -> tuple[str, ...]:
    """Return ordered normalized non-stop terms extracted from `text`."""
    return tuple(span.token for span in tokenize_with_spans(text))


def _check_query_string(raw_query: str) -> None:
    if type(raw_query) is not str or len(raw_query) > MAX_QUERY_CHARS:
        raise DomainValidationError("invalid_search_query")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_query):
        raise DomainValidationError("invalid_search_query")
    bad_utf8 = False
    try:
        raw_query.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        bad_utf8 = True
    if bad_utf8:
        raise DomainValidationError("invalid_search_query")


def _iter_validated_query_tokens(raw_query: str) -> Iterator[str]:
    for raw_word, _start, _end in _iter_raw_word_spans(raw_query):
        for token in normalize_token(raw_word):
            if len(token) > MAX_TERM_CHARS:
                raise DomainValidationError("invalid_search_query")
            if token not in STOP_WORDS:
                yield token


def parse_search_query(raw_query: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Validate and normalize a search query into `(ordered_terms, unique_terms)`.

    Raises `DomainValidationError("invalid_search_query")` on non-string input,
    control characters, invalid UTF-8 surrogates, length > `MAX_QUERY_CHARS`,
    any normalized token > `MAX_TERM_CHARS`, or > `MAX_QUERY_TERMS` unique terms.
    """
    _check_query_string(raw_query)
    ordered = tuple(_iter_validated_query_tokens(raw_query))
    unique = tuple(dict.fromkeys(ordered))
    if len(unique) > MAX_QUERY_TERMS:
        raise DomainValidationError("invalid_search_query")
    return ordered, unique


def _append_non_empty_str(segments: list[str], value: Any) -> None:
    if type(value) is str and value.strip():
        segments.append(value.strip())


def searchable_metadata_segments(metadata: Mapping[str, Any]) -> tuple[str, ...]:
    """Extract ordered searchable public metadata text segments (never original_filename)."""
    segments: list[str] = []
    _append_non_empty_str(segments, metadata.get("display_name"))

    tags = metadata.get("tags")
    if isinstance(tags, (list, tuple)):
        for tag in tags:
            _append_non_empty_str(segments, tag)

    category = metadata.get("category")
    if type(category) is str and category.strip():
        segments.append(category.strip().replace("_", " "))

    _append_non_empty_str(segments, metadata.get("issue_date"))
    _append_non_empty_str(segments, metadata.get("expiry_date"))

    tax_year = metadata.get("tax_year")
    if type(tax_year) is int:
        segments.append(str(tax_year))

    return tuple(segments)


def _add_unique_terms(
    target: list[str],
    seen: set[str],
    text: str,
    *,
    cap: int,
) -> None:
    if len(target) >= cap:
        return
    for span in tokenize_with_spans(text):
        if span.token in seen:
            continue
        seen.add(span.token)
        target.append(span.token)
        if len(target) >= cap:
            return


def extract_document_terms(
    metadata: Mapping[str, Any],
    text: str | None,
    *,
    max_terms: int = MAX_INDEXED_TERMS_PER_DOC,
) -> tuple[str, ...]:
    """Extract bounded unique normalized terms from public metadata and OCR text."""
    terms: list[str] = []
    seen: set[str] = set()
    for segment in searchable_metadata_segments(metadata):
        _add_unique_terms(terms, seen, segment, cap=max_terms)
    if type(text) is str and text:
        _add_unique_terms(terms, seen, text, cap=max_terms)
    return tuple(terms)


def compute_blind_digests(
    cipher: VaultCipher,
    terms: Iterable[str],
) -> tuple[bytes, ...]:
    """Compute unique keyed HMAC-SHA256 blind-index digests for normalized terms."""
    seen: set[bytes] = set()
    digests: list[bytes] = []
    for term in terms:
        digest = cipher.blind_term_digest(term)
        if digest not in seen:
            seen.add(digest)
            digests.append(digest)
    return tuple(digests)


def _find_phrase_span(
    spans: Sequence[TokenSpan],
    phrase: tuple[str, ...],
) -> tuple[int, int] | None:
    """Return `(char_start, char_end)` of the first contiguous phrase match, if any."""
    phrase_len = len(phrase)
    if phrase_len < 2 or len(spans) < phrase_len:
        return None
    first_tok = phrase[0]
    limit = len(spans) - phrase_len + 1
    for idx in range(limit):
        if spans[idx].token != first_tok:
            continue
        if all(spans[idx + off].token == phrase[off] for off in range(1, phrase_len)):
            return spans[idx].start, spans[idx + phrase_len - 1].end
    return None


def _pick_shorter_window(
    best: tuple[int, int, int] | None,
    cand_start: int,
    cand_end: int,
    distinct: int,
) -> tuple[int, int, int]:
    if best is None or (cand_end - cand_start) < (best[1] - best[0]):
        return cand_start, cand_end, distinct
    return best


def _find_tightest_window(
    spans: Sequence[TokenSpan],
    targets: frozenset[str],
) -> tuple[int, int, int] | None:
    """Find `(start, end, distinct_hits)` for the tightest span covering matched targets."""
    hits = [span for span in spans if span.token in targets]
    if not hits:
        return None
    max_distinct = len({span.token for span in hits})
    if max_distinct == 1:
        return hits[0].start, hits[0].end, 1

    counts: dict[str, int] = {}
    have = 0
    left = 0
    best: tuple[int, int, int] | None = None

    for span in hits:
        tok = span.token
        counts[tok] = counts.get(tok, 0) + 1
        have += int(counts[tok] == 1)
        while have == max_distinct:
            best = _pick_shorter_window(best, hits[left].start, span.end, max_distinct)
            left_tok = hits[left].token
            counts[left_tok] -= 1
            have -= int(counts[left_tok] == 0)
            left += 1
    return best


def _collapse_whitespace(text: str) -> str:
    cleaned_chars = [
        " " if (ch.isspace() or ord(ch) < 32 or ord(ch) == 127) else ch for ch in text
    ]
    return " ".join("".join(cleaned_chars).split())


def _adjust_window_bounds(
    raw_text: str,
    win_start: int,
    win_end: int,
) -> tuple[int, int]:
    """Snap window edges to nearby whitespace boundaries when possible."""
    if win_start > 0 and not raw_text[win_start - 1].isspace():
        space = raw_text.find(" ", win_start, win_end)
        if space != -1 and space - win_start <= 24:
            win_start = space + 1
    if win_end < len(raw_text) and not raw_text[win_end].isspace():
        space = raw_text.rfind(" ", win_start, win_end)
        if space != -1 and win_end - space <= 24:
            win_end = space
    return win_start, win_end


def _slice_bounded_snippet(
    raw_text: str,
    focus_start: int,
    focus_end: int,
    *,
    max_chars: int = MAX_SNIPPET_CHARS,
) -> tuple[str, bool, bool]:
    """Slice a whitespace-normalized snippet <= `max_chars` centered around focus."""
    total = len(raw_text)
    focus_len = max(focus_end - focus_start, 0)
    if focus_len >= max_chars:
        win_start = focus_start
        win_end = min(total, focus_start + max_chars)
    else:
        pad = (max_chars - focus_len) // 2
        win_start = max(0, focus_start - pad)
        win_end = min(total, win_start + max_chars)
        win_start = max(0, win_end - max_chars)
        win_start, win_end = _adjust_window_bounds(raw_text, win_start, win_end)

    collapsed = _collapse_whitespace(raw_text[win_start:win_end])
    truncated_start = win_start > 0
    truncated_end = win_end < total
    if len(collapsed) > max_chars:
        collapsed = collapsed[:max_chars].rstrip()
        truncated_end = True
    return collapsed, truncated_start, truncated_end


def _build_metadata_snippet(
    segments: Sequence[str],
    query_set: frozenset[str],
    *,
    max_chars: int = MAX_SNIPPET_CHARS,
) -> tuple[str, bool, bool]:
    """Build a bounded snippet from metadata segments matching query terms."""
    matched: list[str] = []
    for seg in segments:
        seg_terms = {span.token for span in tokenize_with_spans(seg)}
        if seg_terms & query_set:
            matched.append(_collapse_whitespace(seg))
    joined = " · ".join(item for item in matched if item)
    if len(joined) <= max_chars:
        return joined, False, False
    return joined[:max_chars].rstrip(), False, True


def _compute_rank_key(
    *,
    phrase_in_meta: bool,
    phrase_text_span: tuple[int, int] | None,
    text_window: tuple[int, int, int] | None,
    meta_hits: int,
    text_hits: int,
) -> tuple[int, int, int, int]:
    phrase_rank = 2 if phrase_in_meta else int(phrase_text_span is not None)
    if phrase_text_span is not None:
        span_width = phrase_text_span[1] - phrase_text_span[0]
    elif text_window is not None:
        span_width = text_window[1] - text_window[0]
    else:
        span_width = 0
    proximity_rank = -min(span_width, 1_000_000) if text_hits > 0 else -1_000_001
    return (phrase_rank, meta_hits, text_hits, proximity_rank)


def _tokenize_candidate_sources(
    metadata: Mapping[str, Any],
    text: str | None,
) -> tuple[
    tuple[str, ...], list[list[TokenSpan]], set[str], str, list[TokenSpan], set[str]
]:
    segments = searchable_metadata_segments(metadata)
    meta_spans = [tokenize_with_spans(seg) for seg in segments]
    meta_terms = {span.token for seg_spans in meta_spans for span in seg_spans}
    text_str = text if type(text) is str else ""
    text_spans = tokenize_with_spans(text_str) if text_str else []
    text_terms = {span.token for span in text_spans}
    return segments, meta_spans, meta_terms, text_str, text_spans, text_terms


def evaluate_search_candidate(
    *,
    ordered_query: tuple[str, ...],
    unique_query: tuple[str, ...],
    metadata: Mapping[str, Any],
    text: str | None,
    max_snippet_chars: int = MAX_SNIPPET_CHARS,
) -> CandidateMatch | None:
    """Locally verify exact normalized all-word membership, rank, and build snippet."""
    if not unique_query:
        return None
    query_set = frozenset(unique_query)
    segments, meta_spans, meta_terms, text_str, text_spans, text_terms = (
        _tokenize_candidate_sources(metadata, text)
    )
    if not query_set.issubset(meta_terms | text_terms):
        return None

    phrase_in_meta = any(
        _find_phrase_span(seg_spans, ordered_query) is not None
        for seg_spans in meta_spans
    )
    phrase_text_span = _find_phrase_span(text_spans, ordered_query)
    meta_hits = len(query_set & meta_terms)
    text_window = _find_tightest_window(text_spans, query_set)
    text_hits = text_window[2] if text_window is not None else 0

    snippet = _select_snippet(
        segments=segments,
        text_str=text_str,
        query_set=query_set,
        unique_query=unique_query,
        phrase_in_meta=phrase_in_meta,
        phrase_text_span=phrase_text_span,
        text_window=text_window,
        meta_hits=meta_hits,
        text_hits=text_hits,
        max_snippet_chars=max_snippet_chars,
    )
    rank_key = _compute_rank_key(
        phrase_in_meta=phrase_in_meta,
        phrase_text_span=phrase_text_span,
        text_window=text_window,
        meta_hits=meta_hits,
        text_hits=text_hits,
    )
    return CandidateMatch(rank_key=rank_key, snippet=snippet)


def _select_snippet(
    *,
    segments: Sequence[str],
    text_str: str,
    query_set: frozenset[str],
    unique_query: tuple[str, ...],
    phrase_in_meta: bool,
    phrase_text_span: tuple[int, int] | None,
    text_window: tuple[int, int, int] | None,
    meta_hits: int,
    text_hits: int,
    max_snippet_chars: int,
) -> SearchSnippet:
    prefer_metadata = text_hits == 0 or (
        phrase_in_meta and phrase_text_span is None and meta_hits >= text_hits
    )
    if prefer_metadata:
        body, trunc_start, trunc_end = _build_metadata_snippet(
            segments, query_set, max_chars=max_snippet_chars
        )
        return SearchSnippet(
            text=body,
            source="metadata",
            phrase_match=phrase_in_meta,
            matched_terms=unique_query,
            truncated_start=trunc_start,
            truncated_end=trunc_end,
        )

    focus_start, focus_end = (
        phrase_text_span
        if phrase_text_span is not None
        else (text_window[0], text_window[1])  # type: ignore[index]
    )
    body, trunc_start, trunc_end = _slice_bounded_snippet(
        text_str, focus_start, focus_end, max_chars=max_snippet_chars
    )
    return SearchSnippet(
        text=body,
        source="text",
        phrase_match=phrase_text_span is not None,
        matched_terms=unique_query,
        truncated_start=trunc_start,
        truncated_end=trunc_end,
    )
