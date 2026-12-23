"""Comprehensive behavioral tests for NM-268 R1 encrypted document domain.

Exercises all domain capabilities through public `DocumentStore`, `DocumentQuery`,
`DocumentCorrection`, `search`, and `models` interfaces using in-memory fake keys,
fake OCR/classifier seams, synthetic fixtures, and isolated scratch SQLite DBs.
Never touches Keychain, network, live data, or full CI.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from nm_core.errors import SafeError
from nm_svc_documents import (
    BACKUP_AGING_NOTICE,
    DOCUMENT_STATE_ERROR_CODES,
    DOMAIN_VALIDATION_ERROR_CODES,
    MAX_LIST_LIMIT,
    MAX_QUERY_CHARS,
    MAX_QUERY_TERMS,
    MAX_SEARCH_CANDIDATES,
    MAX_SNIPPET_CHARS,
    MAX_TAGS,
    MAX_TEXT_LIMIT,
    STOP_WORDS,
    TRASH_RETENTION_DAYS,
    DocumentCorrection,
    DocumentDetail,
    DocumentNotFoundError,
    DocumentProcessor,
    DocumentQuery,
    DocumentStateError,
    DocumentStore,
    DomainValidationError,
    FakeOCRBackend,
    InMemoryKeyAdapter,
    OCRResult,
    PageOCR,
    VaultCorruptionError,
    VaultError,
    VaultNotReadyError,
    VersionConflictError,
    evaluate_search_candidate,
    extract_document_terms,
    normalize_token,
    parse_search_query,
    purge_confirmation_token,
    tokenize_terms,
    tokenize_with_spans,
)

PDF_BYTES = b"%PDF-1.4\n% SYNTHETIC-R1-ORIGINAL-CANARY-8123-NEVER-LEAK\n%%EOF\n"

CANARY_FILENAME = "canary_r1_original_filename_secret_9012.pdf"
CANARY_DISPLAY = "Canary-R1-Display-Title-7741"
CANARY_TAG = "canary-r1-tag-6652"
CANARY_OCR_TOKEN = "CANARYR1OCRWORD5589"
CANARY_QUERY_TOKEN = "canaryr1querytoken4490"

BASE_CANARIES: tuple[bytes, ...] = (
    b"SYNTHETIC-R1-ORIGINAL-CANARY-8123",
    CANARY_FILENAME.encode("utf-8"),
    CANARY_DISPLAY.encode("utf-8"),
    CANARY_TAG.encode("utf-8"),
    CANARY_OCR_TOKEN.encode("utf-8"),
    CANARY_QUERY_TOKEN.encode("utf-8"),
)


def _make_ready_store(
    tmp_path: Path,
    seed: bytes = b"r1-deterministic-key",
    *,
    name: str = "documents.db",
) -> tuple[DocumentStore, InMemoryKeyAdapter, Path]:
    db_path = tmp_path / name
    adapter = InMemoryKeyAdapter.from_seed(seed)
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    return store, adapter, db_path


def _checkpoint_all_db_bytes(db_path: Path) -> bytes:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    buf = bytearray()
    for path in sorted(db_path.parent.iterdir()):
        if path.is_file() and path.name.startswith(db_path.name):
            buf.extend(path.read_bytes())
    return bytes(buf)


def _assert_no_canaries(raw: bytes, extra: tuple[bytes, ...] = ()) -> None:
    lowered = raw.lower()
    for needle in (*BASE_CANARIES, *extra):
        assert needle not in raw, f"leaked canary: {needle!r}"
        assert needle.lower() not in lowered, f"leaked case-folded canary: {needle!r}"


def _assert_fixed_safe_error(
    exc: BaseException,
    *,
    expected_type: type[VaultError],
    expected_code: str,
    canary: str,
) -> None:
    assert isinstance(exc, expected_type)
    assert isinstance(exc, SafeError)
    assert exc.code == expected_code
    assert str(exc) == expected_code
    assert exc.__cause__ is None
    assert exc.__context__ is None
    for rendered in (str(exc), repr(exc), repr(exc.args)):
        assert canary not in rendered
        assert canary.lower() not in rendered.lower()


def _ingest_and_complete(
    store: DocumentStore,
    *,
    text: str,
    metadata: dict[str, Any] | None = None,
    state: str = "ready",
    review_state: str = "none",
    source_kind: str = "web",
    source_ref: str | None = None,
    original: bytes = PDF_BYTES,
) -> DocumentDetail:
    receipt = store.ingest(
        original,
        mime="application/pdf",
        source_kind=source_kind,  # type: ignore[arg-type]
        source_ref=source_ref,
        metadata=metadata or {},
    )
    claim = store.claim_next_job()
    assert claim is not None and claim.document_id == receipt.id
    store.complete_job(
        receipt.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        metadata=metadata or {},
        text=text,
        state=state,  # type: ignore[arg-type]
        review_state=review_state,  # type: ignore[arg-type]
    )
    return store.get_document(receipt.id)


def _ingest_via_processor(
    store: DocumentStore,
    *,
    ocr_text: str,
    metadata: dict[str, Any] | None = None,
    pages: tuple[PageOCR, ...] | None = None,
    truncated: bool = False,
) -> DocumentDetail:
    receipt = store.ingest(
        PDF_BYTES,
        mime="application/pdf",
        source_kind="web",
        metadata=metadata or {},
    )
    if pages is not None:

        class _StaticOCR:
            def recognize(self, _data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
                joined = "\n\n".join(p.text for p in pages if p.text)
                return OCRResult(
                    mime=mime,
                    page_count=len(pages),
                    pages=pages,
                    text=joined,
                    truncated=truncated,
                    elapsed_ms=4.0,
                    peak_rss_mb=32.0,
                    backend="fake",
                )

        proc = DocumentProcessor(store, ocr_backend=_StaticOCR())
    else:
        proc = DocumentProcessor(
            store, ocr_backend=FakeOCRBackend({"application/pdf": ocr_text})
        )
    outcome = proc.run_one()
    assert outcome is not None and outcome.document_id == receipt.id
    return store.get_document(receipt.id)


def _install_abort_trigger(
    db_path: Path,
    *,
    name: str,
    event: str,
    table: str,
) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            f"""
            CREATE TRIGGER {name}
            BEFORE {event} ON {table}
            BEGIN
                SELECT RAISE(ABORT, 'injected {table} failure');
            END
            """
        )
        conn.commit()


def _drop_trigger(db_path: Path, name: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.commit()


# ---------------------------------------------------------------------------
# 1. Normalization, stop words, blind-index stability, key isolation & privacy
# ---------------------------------------------------------------------------


def test_normalization_diacritics_casefold_stop_words_and_exact_query_bounds():
    # Unicode NFKC + casefold + NFKD diacritic stripping + soft-hyphen removal + stop words.
    tokens = tokenize_terms(
        "Le Café d'été: Straße, ﬁle, pass\u00adport, driver's licence, 2029-08-15, T4!"
    )
    assert tokens == (
        "cafe",
        "ete",
        "strasse",
        "file",
        "passport",
        "driver",
        "licence",
        "2029",
        "08",
        "15",
        "t4",
    )
    # Fixed documented stop words are filtered; short domain codes stay searchable.
    for word in ("the", "and", "of", "de", "les", "a", "s", "d"):
        assert word in STOP_WORDS
    assert tokenize_terms("the and of de les pour") == ()
    assert tokenize_terms("T4 W2 ID BC ON QC") == ("t4", "w2", "id", "bc", "on", "qc")

    # Query parsing preserves phrase order and deduplicates unique terms.
    ordered, unique = parse_search_query("  Café   the   PASSPORT   cafe ")
    assert ordered == ("cafe", "passport", "cafe")
    assert unique == ("cafe", "passport")

    # Reject oversized queries, too many distinct terms, control chars, surrogates, over-long word.
    bad_queries: list[Any] = [
        123,
        "a" * (MAX_QUERY_CHARS + 1),
        " ".join(f"term{i}" for i in range(MAX_QUERY_TERMS + 1)),
        "word\nnewline",
        "word\x00nul",
        f"secret-{CANARY_QUERY_TOKEN}\ud800",
        "x" * 129,
    ]
    for bad in bad_queries:
        with pytest.raises(DomainValidationError) as exc_info:
            parse_search_query(bad)
        _assert_fixed_safe_error(
            exc_info.value,
            expected_type=DomainValidationError,
            expected_code="invalid_search_query",
            canary=CANARY_QUERY_TOKEN,
        )


def test_blind_index_key_stability_key_isolation_and_zero_plaintext_in_db(
    tmp_path, monkeypatch, caplog
):
    isolated_tmp = tmp_path / "tmpdir-domain"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    caplog.set_level(logging.DEBUG)

    store_a, _, db_a = _make_ready_store(tmp_path, b"vault-key-alpha", name="a.db")
    store_b, _, db_b = _make_ready_store(tmp_path, b"vault-key-beta", name="b.db")

    meta = {
        "display_name": CANARY_DISPLAY,
        "original_filename": CANARY_FILENAME,
        "category": "passport",
        "tags": [CANARY_TAG],
        "issue_date": "2021-05-14",
        "expiry_date": "2031-05-14",
        "confirmations": {
            "category": True,
            "issue_date": True,
            "expiry_date": True,
            "tax_year": False,
        },
    }
    text = f"CANADA PASSPORT {CANARY_OCR_TOKEN} EXPIRY 2031-05-14"

    doc_a1 = _ingest_and_complete(store_a, text=text, metadata=meta)
    doc_a2 = _ingest_and_complete(store_a, text=text, metadata=meta)
    doc_b1 = _ingest_and_complete(store_b, text=text, metadata=meta)

    with closing(sqlite3.connect(db_a)) as conn_a:
        terms_a1 = {
            r[0]
            for r in conn_a.execute(
                "SELECT term_digest FROM document_terms WHERE document_id = ?",
                (doc_a1.id,),
            ).fetchall()
        }
        terms_a2 = {
            r[0]
            for r in conn_a.execute(
                "SELECT term_digest FROM document_terms WHERE document_id = ?",
                (doc_a2.id,),
            ).fetchall()
        }
    with closing(sqlite3.connect(db_b)) as conn_b:
        terms_b1 = {
            r[0]
            for r in conn_b.execute(
                "SELECT term_digest FROM document_terms WHERE document_id = ?",
                (doc_b1.id,),
            ).fetchall()
        }

    # Same master key produces identical blind digests; different master key produces disjoint digests.
    assert len(terms_a1) > 0
    assert terms_a1 == terms_a2
    assert len(terms_b1) == len(terms_a1)
    assert terms_a1.isdisjoint(terms_b1)
    assert all(type(d) is bytes and len(d) == 32 for d in terms_a1)

    # original_filename is NEVER indexed and NEVER exposed on public models.
    assert "secret" not in extract_document_terms(meta, text)
    assert store_a.list_documents({"q": "9012"}).items == ()
    assert CANARY_FILENAME not in repr(doc_a1.to_dict())

    # Execute search & detail & text read, then inspect DB bytes, logs, reprs, and TMPDIR.
    page = store_a.list_documents({"q": f"passport {CANARY_OCR_TOKEN}"})
    assert len(page.items) == 2
    text_range = store_a.get_document_text(doc_a1.id, offset=0, limit=64)

    _assert_no_canaries(
        _checkpoint_all_db_bytes(db_a),
        extra=(b"2031-05-14", b"2021-05-14", b"passport"),
    )
    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records).encode()
    _assert_no_canaries(
        combined_logs, extra=(b"2031-05-14", b"2021-05-14", b"passport")
    )

    for obj in (
        doc_a1,
        doc_a1.metadata,
        doc_a1.metadata.confirmations,
        page,
        page.items[0],
        page.items[0].snippet,
        text_range,
        DocumentQuery(q=CANARY_QUERY_TOKEN, tag=CANARY_TAG, category="passport"),
        DocumentCorrection(
            display_name=CANARY_DISPLAY,
            tags=(CANARY_TAG,),
            category="passport",
            expiry_date="2031-05-14",
        ),
    ):
        rendered = f"{obj!r}\n{obj!s}".encode()
        _assert_no_canaries(rendered, extra=(b"2031-05-14", b"passport"))

    assert list(isolated_tmp.iterdir()) == []


# ---------------------------------------------------------------------------
# 2. Exact all-word AND search, local verification, phrase ranking & snippets
# ---------------------------------------------------------------------------


def test_exact_all_word_and_search_phrase_ranking_and_bounded_snippets(tmp_path):
    store, _, db_path = _make_ready_store(tmp_path, b"r1-search-rank")

    # Doc 1: terms present far apart in OCR text (no phrase match).
    filler = " ".join(f"word{i}" for i in range(60))
    doc_far = _ingest_and_complete(
        store,
        metadata={"display_name": "Apartment Contract", "category": "lease"},
        text=f"Intro pet policy {filler} ends with clause details for unit 4B.",
    )
    # Doc 2: exact contiguous phrase in OCR text.
    doc_phrase_text = _ingest_and_complete(
        store,
        metadata={"display_name": "Residential Tenancy", "category": "lease"},
        text=f"Section 12 {filler} includes an explicit pet clause allowing one cat {filler}.",
    )
    # Doc 3: exact contiguous phrase in display_name metadata (highest rank).
    doc_phrase_meta = _ingest_and_complete(
        store,
        metadata={
            "display_name": "Pet Clause Addendum",
            "category": "lease",
            "tags": ["housing"],
        },
        text="Signed addendum regarding animals in the building.",
    )
    # Doc 4: only one of the two words ("pet" without "clause") -> must NOT match AND.
    _ingest_and_complete(
        store,
        metadata={"display_name": "Vet Receipt", "category": "other"},
        text="Annual pet checkup vaccination invoice.",
    )
    # Doc 5: diacritic/case variant ("pét" + "CLAUSÉ") -> MUST match exact normalized AND!
    doc_diacritic = _ingest_and_complete(
        store,
        metadata={"display_name": "Bail Montréal", "category": "lease"},
        text="Accord spécial: pét clausé signé à Montréal.",
    )

    # Exact all-word AND search: prefix/substring/stemming/fuzzy MUST NOT match.
    assert store.list_documents({"q": "claus"}).items == ()  # prefix rejected
    assert store.list_documents({"q": "lause"}).items == ()  # substring rejected
    assert store.list_documents({"q": "clauses"}).items == ()  # stemming rejected
    assert store.list_documents({"q": "clauze"}).items == ()  # fuzzy rejected

    # Stop-word-only query returns empty, NEVER lists all documents.
    stop_only = store.list_documents({"q": "the and of le la"})
    assert stop_only.items == ()
    assert stop_only.has_more is False

    # Multi-word AND search ranks metadata phrase > text phrase > scattered terms.
    res = store.list_documents({"q": "pet clause"})
    ids = [item.id for item in res.items]
    assert len(ids) == 4
    assert doc_phrase_meta.id == ids[0]
    assert doc_phrase_text.id in ids[1:3]
    assert doc_diacritic.id in ids[1:3]
    assert doc_far.id == ids[3]

    # Metadata phrase item has source='metadata' and phrase_match=True.
    assert res.items[0].snippet is not None
    assert res.items[0].snippet.source == "metadata"
    assert res.items[0].snippet.phrase_match is True
    assert len(res.items[0].snippet.text) <= MAX_SNIPPET_CHARS

    # Text phrase item has bounded OCR snippet centered around the phrase.
    phrase_item = next(i for i in res.items if i.id == doc_phrase_text.id)
    assert phrase_item.snippet is not None
    assert phrase_item.snippet.source == "text"
    assert phrase_item.snippet.phrase_match is True
    assert "pet clause" in phrase_item.snippet.text.lower()
    assert len(phrase_item.snippet.text) <= MAX_SNIPPET_CHARS
    assert phrase_item.snippet.truncated_start is True
    assert phrase_item.snippet.truncated_end is True

    # Diacritic query matches identically.
    diac_res = store.list_documents({"q": "PÉT   CLAUSÉ"})
    assert {i.id for i in diac_res.items} == set(ids)

    # Local verification rejects false-positive blind-index digests injected into SQLite.
    doc_target = _ingest_and_complete(
        store,
        metadata={"display_name": "Plain Note", "category": "other"},
        text="Completely unrelated document body.",
    )
    with closing(sqlite3.connect(db_path)) as conn:
        # Copy all blind digests from doc_phrase_meta onto doc_target to simulate hash/index mismatch.
        digests = conn.execute(
            "SELECT term_digest FROM document_terms WHERE document_id = ?",
            (doc_phrase_meta.id,),
        ).fetchall()
        conn.executemany(
            "INSERT OR IGNORE INTO document_terms (document_id, term_digest) VALUES (?, ?)",
            [(doc_target.id, row[0]) for row in digests],
        )
        conn.commit()
    verified_res = store.list_documents({"q": "pet clause"})
    assert doc_target.id not in {i.id for i in verified_res.items}

    # Long unbroken word still produces a strictly bounded snippet <= MAX_SNIPPET_CHARS.
    long_word = "z" * 100
    long_doc = _ingest_and_complete(
        store,
        metadata={"display_name": "Long Word Doc", "category": "other"},
        text=f"{'a' * 300} {long_word} {'b' * 300}",
    )
    long_res = store.list_documents({"q": long_word})
    assert [i.id for i in long_res.items] == [long_doc.id]
    assert long_res.items[0].snippet is not None
    assert len(long_res.items[0].snippet.text) <= MAX_SNIPPET_CHARS


@pytest.mark.parametrize(
    ("cf_char", "label"),
    [
        ("\u200b", "u200b_zwsp"),
        ("\u200d", "u200d_zwj"),
        ("\ufeff", "ufeff_bom"),
    ],
)
def test_document_store_search_strips_unicode_cf_across_index_query_and_snippets(
    tmp_path, cf_char: str, label: str
):
    store, _, db_path = _make_ready_store(tmp_path, f"r1-cf-{label}".encode())
    filler = " ".join(f"pad{i}" for i in range(40))

    doc_cf = _ingest_and_complete(
        store,
        metadata={"display_name": "Travel Record", "category": "other"},
        text=f"Header {filler} Canada pass{cf_char}port renewal {filler} Footer.",
    )
    doc_sep = _ingest_and_complete(
        store,
        metadata={"display_name": "Separated Words", "category": "other"},
        text=(
            f"Canada pass {cf_char} port and pass-{cf_char}port and pass{cf_char}/port."
        ),
    )
    doc_cf_only = _ingest_and_complete(
        store,
        metadata={},
        text=cf_char * 6,
    )

    # Plain query MUST match OCR text containing embedded Unicode Cf (fails on parent 26f03b84).
    plain_res = store.list_documents({"q": "passport"})
    assert [item.id for item in plain_res.items] == [doc_cf.id]
    snippet = plain_res.items[0].snippet
    assert snippet is not None
    assert snippet.source == "text"
    assert snippet.matched_terms == ("passport",)
    assert len(snippet.text) <= MAX_SNIPPET_CHARS
    assert snippet.truncated_start is True
    assert snippet.truncated_end is True
    assert "passport" in tokenize_terms(snippet.text)

    # Query containing Unicode Cf follows the exact same normalization rule as indexed text.
    doc_plain = _ingest_and_complete(
        store,
        metadata={"display_name": "Standard Record", "category": "other"},
        text="Canada passport renewal plain copy.",
    )
    cf_query_res = store.list_documents({"q": f"canada pass{cf_char}port renewal"})
    assert {item.id for item in cf_query_res.items} == {doc_cf.id, doc_plain.id}
    assert all(
        item.snippet is not None and item.snippet.phrase_match
        for item in cf_query_res.items
    )

    # Actual separators with adjacent Cf never merge into "passport", while staying searchable as two words.
    sep_res = store.list_documents({"q": "pass port"})
    assert [item.id for item in sep_res.items] == [doc_sep.id]

    # Cf-only documents index zero terms and Cf-only queries return empty (never list vault).
    with closing(sqlite3.connect(db_path)) as conn:
        cf_only_term_count = conn.execute(
            "SELECT COUNT(*) FROM document_terms WHERE document_id = ?",
            (doc_cf_only.id,),
        ).fetchone()[0]
    assert cf_only_term_count == 0
    cf_only_res = store.list_documents({"q": cf_char * 4})
    assert cf_only_res.items == ()
    assert cf_only_res.has_more is False

    # Heavy leading/trailing Cf padding keeps offsets and snippets bounded and centered on the match.
    doc_padded = _ingest_and_complete(
        store,
        metadata={"display_name": "Padded Record", "category": "other"},
        text=f"{cf_char * 300}unique{cf_char}token{cf_char * 300}",
    )
    padded_res = store.list_documents({"q": "uniquetoken"})
    assert [item.id for item in padded_res.items] == [doc_padded.id]
    padded_snippet = padded_res.items[0].snippet
    assert padded_snippet is not None
    assert len(padded_snippet.text) <= MAX_SNIPPET_CHARS
    assert "uniquetoken" in tokenize_terms(padded_snippet.text)


def test_unicode_cf_tokenization_spans_separators_query_parity_and_snippet_bounds():
    # Every Unicode Cf variant stays inside raw spans and is stripped by normalization.
    for ch in (
        "\u00ad",
        "\u200b",
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u2060",
        "\ufeff",
    ):
        sample = f"pass{ch}port"
        assert tokenize_terms(sample) == ("passport",)
        assert parse_search_query(sample) == (("passport",), ("passport",))

    # Cf-only spans and Cf-obfuscated stop words drop identically across indexing and queries.
    for empty_input in (
        "\u200b\u200d\ufeff",
        "  \u200b \u200d \ufeff  ",
        "\u200b\u0301",
    ):
        assert tokenize_with_spans(empty_input) == []
        assert tokenize_terms(empty_input) == ()
        assert parse_search_query(empty_input) == ((), ())
    assert normalize_token("\u200b\u200d\ufeff") == ()
    assert tokenize_terms("t\u200bhe \ufeffand") == ()
    assert parse_search_query("t\u200bhe \ufeffand") == ((), ())

    # Combining marks + Cf stay attached and normalize cleanly.
    assert tokenize_terms("cafe\u200b\u0301 cafe\u0301\u200b") == ("cafe", "cafe")

    # Actual separators (space, hyphen, slash, underscore, NBSP, newline) never merge across Cf.
    for separated in (
        "pass \u200b port",
        "pass-\u200bport",
        "pass\u200b-port",
        "pass\u200b-\u200dport",
        "pass\u200b/\ufeffport",
        "pass\u200b_\u200dport",
        "pass\u200b\u00a0port",
    ):
        assert tokenize_terms(separated) == ("pass", "port")
        assert parse_search_query(separated) == (("pass", "port"), ("pass", "port"))
    assert tokenize_terms("pass\u200b\n\ufeffport") == ("pass", "port")

    # Offsets remain valid indices into original text, with leading/trailing Cf trimmed.
    raw = (
        "\ufeff\u200bpass\u200bport\u200d \u200b\ufeff " + ("\u200b" * 300) + "renewal"
    )
    spans = tokenize_with_spans(raw)
    assert [s.token for s in spans] == ["passport", "renewal"]
    assert raw[spans[0].start : spans[0].end] == "pass\u200bport"
    assert raw[spans[1].start : spans[1].end] == "renewal"
    for span in spans:
        assert 0 <= span.start < span.end <= len(raw)

    # Query term-length bound still applies to the normalized token after Cf stripping.
    ok_q = ("a" * 64) + "\u200b" + ("b" * 64)
    assert parse_search_query(ok_q) == (("a" * 64 + "b" * 64,), ("a" * 64 + "b" * 64,))
    with pytest.raises(DomainValidationError) as exc_info:
        parse_search_query(("a" * 65) + "\u200b" + ("b" * 64))
    assert exc_info.value.code == "invalid_search_query"

    # Huge internal Cf run inside one token still yields a strictly bounded, safe snippet.
    huge_cf_text = "prefix pass" + ("\u200b" * 300) + "port suffix"
    match = evaluate_search_candidate(
        ordered_query=("passport",),
        unique_query=("passport",),
        metadata={},
        text=huge_cf_text,
    )
    assert match is not None
    assert len(match.snippet.text) <= MAX_SNIPPET_CHARS
    assert match.snippet.truncated_start is True
    assert match.snippet.truncated_end is True


# ---------------------------------------------------------------------------
# 3. Structured filters, 1/50/500-record pagination & cursor validation
# ---------------------------------------------------------------------------


def _query_ids(
    store: DocumentStore,
    query: dict[str, Any],
    *,
    reference_date: date | None = None,
) -> list[str]:
    page = store.list_documents(query, reference_date=reference_date)
    return [item.id for item in page.items]


def _walk_all_pages(
    store: DocumentStore,
    base_query: dict[str, Any],
    *,
    expect_snippet: bool,
) -> list[str]:
    collected: list[str] = []
    cursor: str | None = None
    limit = int(base_query["limit"])
    while True:
        page = store.list_documents({**base_query, "cursor": cursor})
        assert len(page.items) <= limit
        if expect_snippet:
            assert all(item.snippet is not None for item in page.items)
        collected.extend(item.id for item in page.items)
        if not page.has_more:
            assert page.next_cursor is None
            return collected
        assert page.next_cursor is not None
        cursor = page.next_cursor


def test_structured_filters_and_expiry_windows_after_decrypt(tmp_path):
    store, _, _ = _make_ready_store(tmp_path, b"r1-filters")
    ref = date(2026, 12, 21)

    d_expired = _ingest_and_complete(
        store,
        metadata={
            "display_name": "Expired Passport",
            "category": "passport",
            "expiry_date": "2026-12-21",
            "tags": ["Travel", "ID"],
            "reminders_enabled": True,
            "confirmations": {"category": True, "expiry_date": True},
        },
        text="passport expired renewal",
    )
    d_within7 = _ingest_and_complete(
        store,
        metadata={
            "display_name": "Lease Ending Soon",
            "category": "lease",
            "expiry_date": "2026-12-28",
            "tags": ["Home"],
            "reminders_enabled": False,
            "confirmations": {"category": True, "expiry_date": True},
        },
        text="lease apartment renewal",
    )
    d_within30 = _ingest_and_complete(
        store,
        metadata={
            "display_name": "Warranty Coverage",
            "category": "warranty",
            "expiry_date": "2027-01-15",
            "tags": ["Electronics"],
            "reminders_enabled": True,
            "confirmations": {"category": True, "expiry_date": False},
            "needs_review": True,
        },
        text="warranty renewal appliance",
        state="needs_review",
        review_state="pending",
    )
    d_tax = _ingest_and_complete(
        store,
        metadata={
            "display_name": "T4 Slip 2025",
            "category": "tax_receipt",
            "tax_year": 2025,
            "tags": ["CRA"],
            "confirmations": {"category": True, "tax_year": True},
        },
        text="tax slip 2025 renewal",
    )
    d_trashed = _ingest_and_complete(
        store,
        metadata={
            "display_name": "Old Passport",
            "category": "passport",
            "expiry_date": "2026-12-25",
            "confirmations": {"category": True, "expiry_date": True},
        },
        text="passport renewal trashed",
    )
    store.trash_document(d_trashed.id, expected_version=d_trashed.version)

    # Empty query list never attaches snippets and excludes trashed by default.
    all_active = store.list_documents(reference_date=ref)
    assert {i.id for i in all_active.items} == {
        d_expired.id,
        d_within7.id,
        d_within30.id,
        d_tax.id,
    }
    assert all(i.snippet is None for i in all_active.items)

    # Trash filter lists only trashed docs (both empty-query and text-search).
    assert _query_ids(store, {"trash": True}) == [d_trashed.id]
    assert _query_ids(store, {"q": "renewal", "trash": True}) == [d_trashed.id]
    assert d_trashed.id not in _query_ids(store, {"q": "renewal", "trash": False})

    # Category, review_state, needs_review, tax_year, tag (case-insensitive), reminders_enabled.
    assert _query_ids(store, {"category": "passport"}) == [d_expired.id]
    assert _query_ids(store, {"needs_review": True}) == [d_within30.id]
    assert _query_ids(store, {"review_state": "pending"}) == [d_within30.id]
    assert _query_ids(store, {"tax_year": 2025}) == [d_tax.id]
    assert _query_ids(store, {"tag": "travel"}) == [d_expired.id]
    assert _query_ids(store, {"reminders_enabled": False}) == [d_within7.id]

    # Expiry windows and explicit expiry_from/expiry_to date range.
    assert _query_ids(store, {"expiry_window": "expired"}, reference_date=ref) == [
        d_expired.id
    ]
    assert _query_ids(store, {"expiry_window": "within_7d"}, reference_date=ref) == [
        d_within7.id
    ]
    assert set(
        _query_ids(store, {"expiry_window": "within_30d"}, reference_date=ref)
    ) == {d_within7.id, d_within30.id}
    assert set(
        _query_ids(store, {"expiry_window": "has_expiry"}, reference_date=ref)
    ) == {d_expired.id, d_within7.id, d_within30.id}
    assert _query_ids(
        store,
        {"expiry_from": "2026-12-22", "expiry_to": "2026-12-31"},
        reference_date=ref,
    ) == [d_within7.id]

    # Combined text search + structured filters.
    combined = store.list_documents(
        {"q": "renewal", "category": "warranty", "needs_review": True},
        reference_date=ref,
    )
    assert [i.id for i in combined.items] == [d_within30.id]
    assert combined.items[0].snippet is not None


@pytest.mark.parametrize("count", [1, 50, 500])
def test_list_and_search_pagination_lossless_at_1_50_500_records(tmp_path, count: int):
    store, _, _ = _make_ready_store(tmp_path, f"r1-scale-{count}".encode())

    created_ids: set[str] = set()
    even_ids: set[str] = set()
    for idx in range(count):
        category = "tax_receipt" if idx % 2 == 0 else "lease"
        meta: dict[str, Any] = {
            "display_name": f"Document {idx}",
            "category": category,
            "confirmations": {"category": True},
        }
        if category == "tax_receipt":
            meta["tax_year"] = 2025
        detail = _ingest_and_complete(
            store,
            metadata=meta,
            text=f"commonword item{idx} category {category}",
        )
        created_ids.add(detail.id)
        if idx % 2 == 0:
            even_ids.add(detail.id)

    page_size = min(37, MAX_LIST_LIMIT)
    seen_list = _walk_all_pages(store, {"limit": page_size}, expect_snippet=False)
    assert len(seen_list) == count
    assert set(seen_list) == created_ids

    seen_filtered = _walk_all_pages(
        store, {"category": "tax_receipt", "limit": 23}, expect_snippet=False
    )
    assert len(seen_filtered) == len(even_ids)
    assert set(seen_filtered) == even_ids

    seen_search = _walk_all_pages(
        store, {"q": "commonword", "limit": 41}, expect_snippet=True
    )
    assert len(seen_search) == count
    assert set(seen_search) == created_ids


def test_filter_and_pagination_validation_rejects_bad_inputs_and_mode_mismatch(
    tmp_path,
):
    store, _, _ = _make_ready_store(tmp_path, b"r1-bad-query")
    for idx in range(3):
        _ingest_and_complete(
            store,
            metadata={"display_name": f"Doc {idx}", "category": "other"},
            text=f"sharedtoken body {idx}",
        )

    list_page = store.list_documents({"limit": 1})
    search_page = store.list_documents({"q": "sharedtoken", "limit": 1})
    assert list_page.next_cursor is not None
    assert search_page.next_cursor is not None

    # Passing list cursor to search or search cursor to list fails with invalid_pagination.
    with pytest.raises(DomainValidationError) as err1:
        store.list_documents({"q": "sharedtoken", "cursor": list_page.next_cursor})
    assert err1.value.code == "invalid_pagination"

    with pytest.raises(DomainValidationError) as err2:
        store.list_documents({"cursor": search_page.next_cursor})
    assert err2.value.code == "invalid_pagination"

    # Bad cursors and limits.
    for bad_page in (
        {"limit": 0},
        {"limit": MAX_LIST_LIMIT + 1},
        {"limit": True},
        {"cursor": "not-valid-base64!!!"},
        {"cursor": "e30"},  # {} missing keys
        {"cursor": "x" * 300},
    ):
        with pytest.raises(DomainValidationError) as exc_info:
            store.list_documents(bad_page)
        assert exc_info.value.code == "invalid_pagination"

    # Bad filter keys/values/contradictions.
    for bad_filter in (
        {"unknown_param": "x"},
        {"category": "bogus"},
        {"state": "bogus"},
        {"review_state": "bogus"},
        {"review_state": "pending", "needs_review": False},
        {"review_state": "reviewed", "needs_review": True},
        {"expiry_from": "2027-01-01", "expiry_to": "2026-01-01"},
        {"expiry_window": "within_30d", "expiry_from": "2026-01-01"},
        {"expiry_window": "within_999d"},
        {"tax_year": True},
        {"tax_year": 1800},
        {"reminders_enabled": "yes"},
        {"trash": "true"},
        {"tag": "bad\ntag"},
    ):
        with pytest.raises(DomainValidationError) as exc_info:
            store.list_documents(bad_filter)
        assert exc_info.value.code == "invalid_filter"

    # datetime passed as reference_date (subclass of date) is rejected.
    with pytest.raises(DomainValidationError) as ref_err:
        store.list_documents(reference_date=datetime.now(UTC))  # type: ignore[arg-type]
    assert ref_err.value.code == "invalid_filter"


# ---------------------------------------------------------------------------
# 4. Detail and bounded text range / multi-page slicing
# ---------------------------------------------------------------------------


def test_detail_and_bounded_text_range_with_multipage_and_blank_pages(tmp_path):
    store, _, _ = _make_ready_store(tmp_path, b"r1-text-range")

    # Pending doc before OCR has text=None.
    pending = store.ingest(
        PDF_BYTES,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "Pending Scan", "original_filename": CANARY_FILENAME},
    )
    pending_detail = store.get_document(pending.id)
    assert pending_detail.has_text is False
    assert pending_detail.job_state == "pending"
    assert pending_detail.job_attempts == 0
    assert pending_detail.metadata.display_name == "Pending Scan"

    empty_range = store.get_document_text(pending.id)
    assert empty_range.text is None
    assert empty_range.total_chars == 0
    assert empty_range.has_more is False
    with pytest.raises(DomainValidationError) as no_page:
        store.get_document_text(pending.id, page=1)
    assert no_page.value.code == "invalid_text_range"

    # Multi-page processed document including an empty middle page (page 2) on a fresh store
    # so `pending` remains unprocessed.
    store2, _, _ = _make_ready_store(tmp_path, b"r1-text-range-2", name="text2.db")
    pages = (
        PageOCR(1, "embedded", "PAGE ONE PASSPORT HEADER", 0.99, 2.0),
        PageOCR(2, "embedded", "", 0.99, 1.0),
        PageOCR(3, "vision", "PAGE THREE EXPIRY 2031-05-14", 0.95, 3.0),
    )
    detail = _ingest_via_processor(
        store2,
        ocr_text="",
        pages=pages,
        metadata={"display_name": "Three Page PDF"},
    )
    assert detail.has_text is True
    assert detail.metadata.ocr is not None
    assert detail.metadata.ocr.page_count == 3

    # Full-text chunked walk with offset/limit reconstructs exact joined text.
    rebuilt: list[str] = []
    offset = 0
    while True:
        chunk = store2.get_document_text(detail.id, offset=offset, limit=10)
        assert chunk.text is not None
        assert chunk.returned_chars == len(chunk.text) <= 10
        rebuilt.append(chunk.text)
        if not chunk.has_more:
            assert chunk.next_offset is None
            break
        assert chunk.next_offset is not None
        offset = chunk.next_offset
    assert (
        "".join(rebuilt) == "PAGE ONE PASSPORT HEADER\n\nPAGE THREE EXPIRY 2031-05-14"
    )

    # Exact per-page slicing including empty page 2 and offset within page 3.
    p1 = store2.get_document_text(detail.id, page=1)
    p2 = store2.get_document_text(detail.id, page=2)
    p3 = store2.get_document_text(detail.id, page=3, offset=5, limit=12)
    assert p1.text == "PAGE ONE PASSPORT HEADER"
    assert p2.text == ""
    assert p2.total_chars == 0
    assert p3.text == "THREE EXPIRY"
    assert p3.has_more is True
    assert p3.next_offset == 17

    # Bounds and invalid parameters rejected.
    for kwargs in (
        {"page": 0},
        {"page": 4},
        {"page": True},
        {"offset": -1},
        {"offset": True},
        {"limit": 0},
        {"limit": MAX_TEXT_LIMIT + 1},
        {"limit": False},
    ):
        with pytest.raises(DomainValidationError) as exc_info:
            store2.get_document_text(detail.id, **kwargs)  # type: ignore[arg-type]
        assert exc_info.value.code == "invalid_text_range"


# ---------------------------------------------------------------------------
# 5. CAS corrections, allowlist, impossible combos, confirmations & concurrency
# ---------------------------------------------------------------------------


def test_corrections_allowlist_impossible_combos_confirmations_and_reindex(tmp_path):
    store, _, _ = _make_ready_store(tmp_path, b"r1-corrections")
    doc = _ingest_and_complete(
        store,
        metadata={
            "display_name": "Initial Draft",
            "original_filename": CANARY_FILENAME,
            "category": "passport",
            "issue_date": "2021-05-14",
            "expiry_date": "2031-05-14",
            "confirmations": {
                "category": False,
                "issue_date": False,
                "expiry_date": False,
                "tax_year": False,
            },
            "needs_review": True,
        },
        text="synthetic passport body",
        state="needs_review",
        review_state="pending",
    )

    # Reject unknown fields, empty patch, bad types/bounds without leaking canaries.
    for bad_patch, expected_code in (
        ({}, "empty_correction"),
        ({"original_filename": "x.pdf"}, "unknown_field"),
        ({"state": "ready"}, "unknown_field"),
        ({"document_number": "12345"}, "unknown_field"),
        ({"display_name": "   "}, "invalid_display_name"),
        ({"display_name": "bad\nline"}, "invalid_display_name"),
        ({"display_name": f"{CANARY_DISPLAY}\ud800"}, "invalid_display_name"),
        ({"category": None}, "invalid_category"),
        ({"category": "receipt"}, "invalid_category"),
        ({"tags": "not-a-list"}, "invalid_tags"),
        ({"tags": [f"t{i}" for i in range(MAX_TAGS + 1)]}, "invalid_tags"),
        ({"tags": [""]}, "invalid_tags"),
        ({"issue_date": "2025-02-29"}, "invalid_date"),
        ({"expiry_date": "20250101"}, "invalid_date"),
        ({"tax_year": True}, "invalid_tax_year"),
        ({"tax_year": 1900}, "invalid_tax_year"),
        ({"reminders_enabled": 1}, "invalid_reminders_enabled"),
        ({"confirmations": {}}, "invalid_confirmations"),
        ({"confirmations": {"display_name": True}}, "invalid_confirmations"),
        ({"confirmations": {"category": "yes"}}, "invalid_confirmations"),
        # Contradicting edited field with explicit False confirmation rejected.
        (
            {"category": "lease", "confirmations": {"category": False}},
            "invalid_confirmations",
        ),
        # Impossible category/date combinations rejected atomically.
        ({"expiry_date": "2020-01-01"}, "expiry_before_issue"),
        ({"category": "tax_receipt"}, "category_expiry_mismatch"),
        ({"category": "other"}, "category_expiry_mismatch"),
        ({"tax_year": 2025}, "category_tax_year_mismatch"),
    ):
        with pytest.raises(DomainValidationError) as exc_info:
            store.correct_document(
                doc.id, expected_version=doc.version, correction=bad_patch
            )
        _assert_fixed_safe_error(
            exc_info.value,
            expected_type=DomainValidationError,
            expected_code=expected_code,
            canary=CANARY_DISPLAY,
        )
    # Version stayed unchanged across all failed validations.
    assert store.get_document(doc.id).version == doc.version

    # Non-review edits (display_name, tags, reminders_enabled) reindex terms and keep needs_review.
    v3 = store.correct_document(
        doc.id,
        expected_version=doc.version,
        correction={
            "display_name": "Updated Passport Name",
            "tags": ["Travel", "travel", "Priority"],
            "reminders_enabled": False,
        },
    )
    assert v3.version == doc.version + 1
    assert v3.state == "needs_review"
    assert v3.review_state == "pending"
    assert v3.metadata.tags == ("Travel", "Priority")
    assert v3.metadata.reminders_enabled is False
    # Old display name term removed from index; new display name + tag immediately searchable.
    assert store.list_documents({"q": "initial"}).items == ()
    assert [i.id for i in store.list_documents({"q": "updated priority"}).items] == [
        doc.id
    ]

    # Partial confirmation leaves needs_review until all present confirmable fields are confirmed.
    v4 = store.correct_document(
        doc.id,
        expected_version=v3.version,
        correction={"confirmations": {"category": True}},
    )
    assert v4.state == "needs_review"
    assert v4.review_state == "pending"
    assert v4.metadata.confirmations.category is True
    assert v4.metadata.confirmations.expiry_date is False

    # Editing issue_date auto-confirms it; explicitly confirming expiry_date finishes review -> ready/reviewed.
    v5 = store.correct_document(
        doc.id,
        expected_version=v4.version,
        correction={
            "issue_date": "2021-06-01",
            "confirmations": {"expiry_date": True},
        },
    )
    assert v5.state == "ready"
    assert v5.review_state == "reviewed"
    assert v5.metadata.needs_review is False
    assert v5.metadata.confirmations.to_dict() == {
        "category": True,
        "issue_date": True,
        "expiry_date": True,
        "tax_year": False,
    }

    # Explicitly unconfirming a present field returns document to needs_review/pending.
    v6 = store.correct_document(
        doc.id,
        expected_version=v5.version,
        correction={"confirmations": {"expiry_date": False}},
    )
    assert v6.state == "needs_review"
    assert v6.review_state == "pending"

    # Switching category to tax_receipt succeeds when simultaneously clearing expiry_date and setting tax_year.
    v7 = store.correct_document(
        doc.id,
        expected_version=v6.version,
        correction={
            "category": "tax_receipt",
            "expiry_date": None,
            "tax_year": 2025,
        },
    )
    assert v7.state == "ready"
    assert v7.review_state == "reviewed"
    assert v7.metadata.category == "tax_receipt"
    assert v7.metadata.expiry_date is None
    assert v7.metadata.tax_year == 2025
    assert (
        v7.metadata.confirmations.expiry_date is True
    )  # explicitly cleared -> confirmed absent
    assert v7.metadata.confirmations.tax_year is True
    assert [i.id for i in store.list_documents({"q": "2025 tax"}).items] == [doc.id]

    # Stale expected_version fails with VersionConflictError and no mutation.
    with pytest.raises(VersionConflictError):
        store.correct_document(
            doc.id,
            expected_version=v6.version,
            correction={"display_name": "Stale Write"},
        )
    assert store.get_document(doc.id).metadata.display_name == "Updated Passport Name"


def test_concurrent_cas_corrections_allow_exactly_one_winner(tmp_path):
    store, _, _ = _make_ready_store(tmp_path, b"r1-concurrent-cas")
    doc = _ingest_and_complete(
        store,
        metadata={"display_name": "Shared Doc", "category": "other"},
        text="concurrent cas document",
    )

    workers = 8
    barrier = threading.Barrier(workers)
    winners: list[tuple[int, int]] = []
    conflicts: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def run_worker(idx: int) -> None:
        barrier.wait(timeout=5.0)
        try:
            res = store.correct_document(
                doc.id,
                expected_version=doc.version,
                correction={"display_name": f"Winner-{idx}", "tags": [f"tag{idx}"]},
            )
            with lock:
                winners.append((idx, res.version))
        except VersionConflictError:
            with lock:
                conflicts.append(idx)
        except Exception as exc:  # noqa: BLE001 - capture any unexpected worker failure
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=run_worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()

    assert errors == []
    assert len(winners) == 1
    assert len(conflicts) == workers - 1
    win_idx, win_ver = winners[0]
    assert win_ver == doc.version + 1

    final = store.get_document(doc.id)
    assert final.version == win_ver
    assert final.metadata.display_name == f"Winner-{win_idx}"
    assert [i.id for i in store.list_documents({"q": f"tag{win_idx}"}).items] == [
        doc.id
    ]
    # Losing tags were never indexed.
    for loser in conflicts:
        assert store.list_documents({"q": f"tag{loser}"}).items == ()


# ---------------------------------------------------------------------------
# 6. Trash, restore, permanent purge, cascade references & exact 30-day boundary
# ---------------------------------------------------------------------------


def test_trash_restore_purge_semantics_and_cascade_deletion(tmp_path):
    store, _, db_path = _make_ready_store(tmp_path, b"r1-trash-purge")
    doc = _ingest_and_complete(
        store,
        metadata={
            "display_name": "Lease Agreement",
            "category": "lease",
            "expiry_date": "2028-06-01",
            "confirmations": {"category": True, "expiry_date": True},
        },
        text="residential lease terms",
        source_ref="trash-source-ref-1",
    )

    # Seed a reminder_receipts row to prove permanent purge cascades every child table.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO reminder_receipts "
            "(document_id, document_version, threshold, event_external_id, emitted_at) "
            "VALUES (?, ?, '30d', ?, '2026-12-21T00:00:00.000000Z')",
            (doc.id, doc.version, f"expiry:{doc.id}:{doc.version}:30d"),
        )
        conn.commit()

    # Active doc cannot be restored or permanently purged.
    with pytest.raises(DocumentStateError) as r_err:
        store.restore_document(doc.id, expected_version=doc.version)
    assert r_err.value.code == "document_not_trashed"

    with pytest.raises(DocumentStateError) as p_err:
        store.purge_document(
            doc.id,
            expected_version=doc.version,
            confirmation=purge_confirmation_token(doc.id),
        )
    assert p_err.value.code == "document_not_trashed"

    # Stale trash fails; valid trash bumps version, re-seals under new AAD, hides from active search.
    with pytest.raises(VersionConflictError):
        store.trash_document(doc.id, expected_version=99)

    trashed = store.trash_document(doc.id, expected_version=doc.version)
    assert trashed.version == doc.version + 1
    assert trashed.deleted_at is not None
    assert store.open_original(doc.id) == PDF_BYTES
    assert store.list_documents({"q": "residential"}).items == ()
    assert [
        i.id for i in store.list_documents({"q": "residential", "trash": True}).items
    ] == [doc.id]
    with pytest.raises(DocumentNotFoundError):
        store.get_document(doc.id, include_trashed=False)
    assert (
        store.get_document(doc.id, include_trashed=True).deleted_at
        == trashed.deleted_at
    )

    # Trashed doc refuses second trash, correction, and reprocess.
    with pytest.raises(DocumentStateError) as t2_err:
        store.trash_document(doc.id, expected_version=trashed.version)
    assert t2_err.value.code == "document_already_trashed"

    with pytest.raises(DocumentStateError) as c_err:
        store.correct_document(
            doc.id,
            expected_version=trashed.version,
            correction={"display_name": "Nope"},
        )
    assert c_err.value.code == "document_trashed"

    with pytest.raises(DocumentStateError) as rp_err:
        store.reprocess_document(doc.id, expected_version=trashed.version)
    assert rp_err.value.code == "document_trashed"

    # Restore bumps version, clears deleted_at, restores active searchability.
    restored = store.restore_document(doc.id, expected_version=trashed.version)
    assert restored.version == trashed.version + 1
    assert restored.deleted_at is None
    assert [i.id for i in store.list_documents({"q": "residential"}).items] == [doc.id]

    # Trash again and verify purge confirmation + version CAS + full cascade delete.
    trashed2 = store.trash_document(doc.id, expected_version=restored.version)
    with pytest.raises(DomainValidationError) as bad_conf:
        store.purge_document(
            doc.id, expected_version=trashed2.version, confirmation="wrong-token"
        )
    assert bad_conf.value.code == "invalid_purge_confirmation"
    with pytest.raises(VersionConflictError):
        store.purge_document(
            doc.id,
            expected_version=trashed2.version - 1,
            confirmation=purge_confirmation_token(doc.id),
        )

    receipt = store.purge_document(
        doc.id,
        expected_version=trashed2.version,
        confirmation=purge_confirmation_token(doc.id),
    )
    assert receipt.document_id == doc.id
    assert receipt.purged_version == trashed2.version
    assert receipt.backup_notice == BACKUP_AGING_NOTICE
    assert "age out" in receipt.backup_notice.lower()

    with pytest.raises(DocumentNotFoundError):
        store.get_document(doc.id)

    with closing(sqlite3.connect(db_path)) as conn:
        for table, col in (
            ("documents", "id"),
            ("document_terms", "document_id"),
            ("document_jobs", "document_id"),
            ("reminder_receipts", "document_id"),
        ):
            count = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", (doc.id,)
            ).fetchone()[0]
            assert count == 0, f"{table} retained orphaned rows after purge"

    # Source reference can be ingested cleanly again after permanent purge.
    reingested = store.ingest(
        PDF_BYTES,
        mime="application/pdf",
        source_kind="web",
        source_ref="trash-source-ref-1",
    )
    assert reingested.created is True
    assert reingested.id != doc.id


def test_trash_retention_30_day_exact_boundary_and_cascade(tmp_path):
    store, _, db_path = _make_ready_store(tmp_path, b"r1-retention")
    now = datetime(2026, 12, 21, 12, 0, 0, 0, tzinfo=UTC)
    exact_cutoff = now - timedelta(days=TRASH_RETENTION_DAYS)

    d_active = _ingest_and_complete(
        store, metadata={"display_name": "Active"}, text="active doc"
    )
    d_just_under = _ingest_and_complete(
        store, metadata={"display_name": "Under 30d"}, text="under boundary"
    )
    d_exact = _ingest_and_complete(
        store, metadata={"display_name": "Exact 30d"}, text="exact boundary"
    )
    d_older = _ingest_and_complete(
        store, metadata={"display_name": "Over 30d"}, text="older boundary"
    )

    t_under = store.trash_document(
        d_just_under.id, expected_version=d_just_under.version
    )
    t_exact = store.trash_document(d_exact.id, expected_version=d_exact.version)
    t_older = store.trash_document(d_older.id, expected_version=d_older.version)

    # Set exact deleted_at timestamps around the 30-day cutoff (microsecond precision).
    ts_under = (exact_cutoff + timedelta(microseconds=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    ts_exact = exact_cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    ts_older = (exact_cutoff - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "UPDATE documents SET deleted_at = ? WHERE id = ?", (ts_under, t_under.id)
        )
        conn.execute(
            "UPDATE documents SET deleted_at = ? WHERE id = ?", (ts_exact, t_exact.id)
        )
        conn.execute(
            "UPDATE documents SET deleted_at = ? WHERE id = ?", (ts_older, t_older.id)
        )
        conn.execute(
            "INSERT INTO reminder_receipts "
            "(document_id, document_version, threshold, event_external_id, emitted_at) "
            "VALUES (?, ?, '7d', ?, ?)",
            (t_exact.id, t_exact.version, f"expiry:{t_exact.id}:7d", ts_exact),
        )
        conn.commit()

    # Naive datetime and out-of-range retention params rejected.
    with pytest.raises(DomainValidationError) as naive_err:
        store.select_expired_trash(now=datetime(2026, 12, 21, 12, 0, 0))
    assert naive_err.value.code == "invalid_retention"
    with pytest.raises(DomainValidationError) as bad_days:
        store.purge_expired_trash(now=now, retention_days=0)
    assert bad_days.value.code == "invalid_retention"

    # Exact boundary: exact_cutoff and older are selected; +1 microsecond is NOT.
    selected = store.select_expired_trash(now=now)
    assert selected == (d_older.id, d_exact.id)

    # Batched purge honors limit and reports has_more.
    batch1 = store.purge_expired_trash(now=now, limit=1)
    assert batch1.purged_ids == (d_older.id,)
    assert batch1.purged_count == 1
    assert batch1.has_more is True

    batch2 = store.purge_expired_trash(now=now, limit=10)
    assert batch2.purged_ids == (d_exact.id,)
    assert batch2.purged_count == 1
    assert batch2.has_more is False

    # Active doc and 29d 23h59m59.999999s trashed doc remain intact; purged docs & child rows gone.
    assert store.get_document(d_active.id).deleted_at is None
    assert store.get_document(d_just_under.id).deleted_at == ts_under
    for gone_id in (d_older.id, d_exact.id):
        with pytest.raises(DocumentNotFoundError):
            store.get_document(gone_id)
        with closing(sqlite3.connect(db_path)) as conn:
            for tbl, col in (
                ("document_terms", "document_id"),
                ("document_jobs", "document_id"),
                ("reminder_receipts", "document_id"),
            ):
                assert (
                    conn.execute(
                        f"SELECT COUNT(*) FROM {tbl} WHERE {col} = ?", (gone_id,)
                    ).fetchone()[0]
                    == 0
                )


# ---------------------------------------------------------------------------
# 7. Corruption rollback, wrong-key fail-closed & error taxonomy
# ---------------------------------------------------------------------------


def test_wrong_key_and_unacknowledged_vault_fail_closed_across_all_domain_ops(tmp_path):
    store, adapter, db_path = _make_ready_store(tmp_path, b"r1-right-key")
    doc = _ingest_and_complete(
        store,
        metadata={"display_name": "Secret Lease", "category": "lease"},
        text="secret lease agreement",
    )
    trashed = _ingest_and_complete(
        store,
        metadata={"display_name": "Trashed Lease", "category": "lease"},
        text="trashed lease agreement",
    )
    trashed_sum = store.trash_document(trashed.id, expected_version=trashed.version)

    # Re-open with WRONG key: every read and write must fail closed with key_unavailable.
    wrong_store = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(b"r1-wrong-key"),
        db_path=db_path,
    )
    wrong_store.initialize()
    assert wrong_store.readiness() == "key_unavailable"

    ops = [
        lambda: wrong_store.list_documents(),
        lambda: wrong_store.list_documents({"q": "lease"}),
        lambda: wrong_store.get_document(doc.id),
        lambda: wrong_store.get_document_text(doc.id),
        lambda: wrong_store.correct_document(
            doc.id, expected_version=doc.version, correction={"display_name": "X"}
        ),
        lambda: wrong_store.trash_document(doc.id, expected_version=doc.version),
        lambda: wrong_store.restore_document(
            trashed.id, expected_version=trashed_sum.version
        ),
        lambda: wrong_store.purge_document(
            trashed.id,
            expected_version=trashed_sum.version,
            confirmation=purge_confirmation_token(trashed.id),
        ),
        lambda: wrong_store.select_expired_trash(),
        lambda: wrong_store.purge_expired_trash(),
        lambda: wrong_store.reprocess_document(doc.id, expected_version=doc.version),
    ]
    for op in ops:
        with pytest.raises(VaultNotReadyError) as exc_info:
            op()
        assert exc_info.value.code == "key_unavailable"

    # Unacknowledged fresh vault fails closed with setup_required.
    unack = DocumentStore(
        key_adapter=adapter,
        db_path=tmp_path / "unack.db",
    )
    unack.initialize()
    with pytest.raises(VaultNotReadyError) as unack_err:
        unack.list_documents()
    assert unack_err.value.code == "setup_required"


@pytest.mark.parametrize(
    "tamper_col",
    ["metadata_ciphertext", "text_ciphertext", "wrapped_dek"],
)
def test_single_corrupt_candidate_fails_closed_before_returning_any_result(
    tmp_path, tamper_col: str
):
    store, _, db_path = _make_ready_store(tmp_path, f"r1-corrupt-{tamper_col}".encode())
    good = _ingest_and_complete(
        store,
        metadata={"display_name": "Clean Doc", "category": "lease"},
        text="sharedkeyword clean lease",
    )
    corrupt = _ingest_and_complete(
        store,
        metadata={"display_name": "Tampered Doc", "category": "lease"},
        text="sharedkeyword tampered lease",
    )

    # Flip one bit in the target ciphertext column of `corrupt`.
    with closing(sqlite3.connect(db_path)) as conn:
        blob = bytearray(
            conn.execute(
                f"SELECT {tamper_col} FROM documents WHERE id = ?", (corrupt.id,)
            ).fetchone()[0]
        )
        blob[-1] ^= 0x01
        conn.execute(
            f"UPDATE documents SET {tamper_col} = ? WHERE id = ?",
            (bytes(blob), corrupt.id),
        )
        conn.commit()

    # Text search hits BOTH rows as SQL candidates and MUST fail closed with zero results/snippets.
    with pytest.raises(VaultCorruptionError) as search_err:
        store.list_documents({"q": "sharedkeyword"})
    assert search_err.value.code == "vault_corrupted"

    # Empty-query list fails closed when scanning metadata/DEK corruption.
    if tamper_col in ("metadata_ciphertext", "wrapped_dek"):
        with pytest.raises(VaultCorruptionError):
            store.list_documents()
        with pytest.raises(VaultCorruptionError):
            store.get_document(corrupt.id)

    # get_document_text fails closed for all three tampered columns.
    with pytest.raises(VaultCorruptionError):
        store.get_document_text(corrupt.id)

    # Mutations on the tampered row fail closed without changing version.
    for mut in (
        lambda: store.correct_document(
            corrupt.id,
            expected_version=corrupt.version,
            correction={"display_name": "Try"},
        ),
        lambda: store.trash_document(corrupt.id, expected_version=corrupt.version),
        lambda: store.reprocess_document(corrupt.id, expected_version=corrupt.version),
    ):
        with pytest.raises(VaultCorruptionError):
            mut()
    assert store.get_summary(corrupt.id).version == corrupt.version  # type: ignore[union-attr]
    # Unrelated clean document remains readable directly.
    assert store.get_document(good.id).metadata.display_name == "Clean Doc"


def test_atomicity_rollback_on_blind_index_or_job_write_failure(tmp_path):
    store, _, db_path = _make_ready_store(tmp_path, b"r1-rollback")
    doc = _ingest_and_complete(
        store,
        metadata={"display_name": "Stable Original", "category": "lease"},
        text="original searchable token",
    )

    # Abort on document_terms INSERT during correct_document -> full rollback of documents & terms.
    _install_abort_trigger(
        db_path, name="abort_terms_ins", event="INSERT", table="document_terms"
    )
    try:
        with pytest.raises(sqlite3.IntegrityError):
            store.correct_document(
                doc.id,
                expected_version=doc.version,
                correction={"display_name": "Should Roll Back", "tags": ["rolledback"]},
            )
    finally:
        _drop_trigger(db_path, "abort_terms_ins")

    after_corr = store.get_document(doc.id)
    assert after_corr.version == doc.version
    assert after_corr.metadata.display_name == "Stable Original"
    assert [i.id for i in store.list_documents({"q": "original"}).items] == [doc.id]
    assert store.list_documents({"q": "rolledback"}).items == ()

    # Abort on document_jobs UPDATE during reprocess_document -> full rollback of documents, jobs & terms.
    _install_abort_trigger(
        db_path, name="abort_jobs_upd", event="UPDATE", table="document_jobs"
    )
    try:
        with pytest.raises(sqlite3.IntegrityError):
            store.reprocess_document(doc.id, expected_version=doc.version)
    finally:
        _drop_trigger(db_path, "abort_jobs_upd")

    after_reproc = store.get_document(doc.id)
    assert after_reproc.version == doc.version
    assert after_reproc.state == "ready"
    assert after_reproc.job_state == "done"
    assert [i.id for i in store.list_documents({"q": "original"}).items] == [doc.id]


def test_domain_error_constructors_reject_unknown_codes_without_canary_leak():
    canary = "PRIVATE-ERROR-CANARY-7733"
    assert "unknown_field" in DOMAIN_VALIDATION_ERROR_CODES
    assert "document_trashed" in DOCUMENT_STATE_ERROR_CODES
    for cls in (DomainValidationError, DocumentStateError):
        with pytest.raises(ValueError) as exc_info:
            cls(canary)
        assert canary not in str(exc_info.value)
        assert canary not in repr(exc_info.value)


def test_list_search_detail_and_text_never_decrypt_original_blobs_and_bound_candidates(
    tmp_path, monkeypatch
):
    import nm_svc_documents.store as store_mod
    from nm_svc_documents.vault import VaultCipher

    store, _, _ = _make_ready_store(tmp_path, b"r1-bounded-candidates")
    monkeypatch.setattr(store_mod, "MAX_SEARCH_CANDIDATES", 5)

    for idx in range(7):
        _ingest_and_complete(
            store,
            metadata={"display_name": f"Bounded {idx}", "category": "lease"},
            text=f"boundedtoken lease item {idx}",
        )

    opened_fields: list[str] = []
    real_open_field = VaultCipher.open_field

    def _spy_open_field(self: VaultCipher, *args: Any, **kwargs: Any) -> bytes:
        field = kwargs.get("field")
        if field is None and len(args) >= 4:
            field = args[3]
        assert field != "original", "read/list/search must never decrypt original BLOBs"
        opened_fields.append(str(field))
        return real_open_field(self, *args, **kwargs)

    monkeypatch.setattr(VaultCipher, "open_field", _spy_open_field)

    # Search bounds candidate decryption to MAX_SEARCH_CANDIDATES (5) and signals truncation.
    search_page = store.list_documents({"q": "boundedtoken", "limit": 10})
    assert len(search_page.items) == 5
    assert search_page.candidates_truncated is True
    assert "original" not in opened_fields

    # Empty-query list decrypts metadata only (never text or original).
    opened_fields.clear()
    list_page = store.list_documents({"limit": 3})
    assert len(list_page.items) == 3
    assert set(opened_fields) == {"metadata"}

    # Detail decrypts metadata only; text range decrypts metadata + text only.
    opened_fields.clear()
    detail = store.get_document(list_page.items[0].id)
    assert set(opened_fields) == {"metadata"}

    opened_fields.clear()
    text_range = store.get_document_text(detail.id, offset=0, limit=16)
    assert text_range.text is not None
    assert set(opened_fields) == {"metadata", "text"}
    assert MAX_SEARCH_CANDIDATES == 1_000
