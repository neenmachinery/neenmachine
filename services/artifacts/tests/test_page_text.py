import sqlite3
import time
from contextlib import closing

import pytest
from nm_svc_artifacts.page_text import (
    END,
    MARK,
    MAX_BODY_CHARS,
    MAX_CAPTION_CHARS,
    captions,
    html_text,
    match_query,
    snippet_parts,
)
from nm_svc_artifacts.storage import _SCHEMA


def test_html_text_keeps_visible_text_only():
    page = (
        b"<!doctype html><html><head><title>Tab title</title>"
        b"<style>p{color:red}</style><script>var hidden = 1</script></head>"
        b"<body><h1>Caf&eacute; &amp; tea</h1><table><tr><td>a</td><td>b</td></tr></table>"
        b"<template>template text</template><noscript>noscript text</noscript>"
        b"<p>bidi\xe2\x80\xaetext \xee\x80\x80forged\xee\x80\x81 mark</p></body></html>"
    )
    assert html_text(page) == "Café & tea a b biditext forged mark"


def test_html_text_without_closing_head_keeps_the_body():
    # The browser ends <head> at <body>; skipping by head nesting dropped the whole page.
    page = b"<html><head><title>t</title><meta charset=utf-8><body><p>visible body text</p>"
    assert html_text(page) == "visible body text"


def test_html_text_stray_end_tag_does_not_hide_later_text():
    assert html_text(b"</script></title><p>after</p><script>x</script>") == "after"


@pytest.mark.parametrize(
    "page",
    [
        b"<p>cut mid-tag <di",
        b"<p>unclosed <div><span>text",
        b"<p>text <!-- unterminated comment",
        b"<p>text <![CDATA[ x",
        b'<p>text <a href="unterminated',
        b"<" * 10_000,
        b"<div>" * 10_000 + b"deep",
        b"\xff\xfe\x00broken utf-8 \xc3",
    ],
)
def test_html_text_never_raises_on_malformed_input(page):
    assert isinstance(html_text(page), str)


def test_html_text_is_capped():
    assert len(html_text(b"<p>" + b"word " * MAX_BODY_CHARS)) == MAX_BODY_CHARS


VTT = (
    "\ufeffWEBVTT - a title\r\nKind: captions\r\n\r\n"
    "NOTE a comment --> not a cue\r\n\r\n"
    "STYLE\r\n::cue { color: red }\r\n\r\n"
    "REGION\r\nid:fred\r\n\r\n"
    "intro\r\n00:01.500 --> 00:04.000 align:start\r\n<v Roger>Hello &amp; <i>welcome</i></v>\r\n\r\n"
    "00:00:05.000 --> 00:00:07.000\r\nsecond <c.red>cue</c> <00:00:06.000>here\r\n\r\n"
    "bad\r\n00:61.000 --> 00:62.000\r\nbad timing is skipped\r\n\r\n"
    "01:02:03.000 --> 01:02:04.000\r\nlater\r\n"
)


def test_captions_parse_cues_and_skip_other_blocks():
    assert captions([VTT.encode()]) == [
        (1, "Hello & welcome second cue here"),
        (3723, "later"),
    ]


def test_captions_group_until_the_group_is_long_and_start_at_its_first_cue():
    cue = "x" * 100
    vtt = "WEBVTT\n\n" + "".join(
        f"00:{n:02d}.000 --> 00:{n:02d}.500\n{cue}\n\n" for n in range(6)
    )
    assert captions([vtt.encode()]) == [
        (0, " ".join([cue] * 3)),
        (3, " ".join([cue] * 3)),
    ]
    # A cue long after the group's first one starts a new group.
    assert captions(
        [b"00:01.000 --> 00:02.000\nearly\n\n00:40.000 --> 00:41.000\nlate"]
    ) == [
        (1, "early"),
        (40, "late"),
    ]
    # A second file starts its own group.
    assert captions(
        [b"00:07.000 --> 00:08.000\none", b"00:09.000 --> 00:10.000\ntwo"]
    ) == [
        (7, "one"),
        (9, "two"),
    ]


def test_captions_clamp_time_and_never_raise_on_huge_numbers():
    # int() of over 4300 digits raised ValueError and stopped startup.
    huge = b"9" * 5000 + b":00:01.000 --> 1:00:02.000\nskipped\n\n"
    late = b"999999999:00:01.000 --> 999999999:00:02.000\nclamped\n"
    assert captions([huge + late]) == [(86400, "clamped")]


def test_captions_are_capped_in_total():
    cue = "y" * 1000
    vtt = "".join(f"00:01.000 --> 00:02.000\n{cue}\n\n" for _ in range(300))
    groups = captions([vtt.encode()] * 2)
    assert sum(len(text) - text.count(" ") for _, text in groups) == MAX_CAPTION_CHARS


def test_captions_with_many_unclosed_cue_tags_are_fast():
    # The tag pattern rescanned to the end of the cue from every "<": about 20 min at 2 MiB.
    started = time.monotonic()
    groups = captions([b"00:01.000 --> 00:02.000\n" + b"<" * 250_000 + b" word"])
    elapsed = time.monotonic() - started
    assert elapsed < 2, f"captions took {elapsed:.1f} s"
    assert groups == [(1, "<" * 250_000 + " word")]


@pytest.fixture
def fts():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(next(sql for sql in _SCHEMA if "page_text USING fts5" in sql))
        db.execute(
            "INSERT INTO page_text (snapshot_id, title, meta, body) VALUES (?, ?, ?, ?)",
            ("s", "Shears", "linear-algebra", "an area-preserving map xx ab running"),
        )
        yield db


def found(db, q):
    """Rows the query matches, or the SQLite error it raised."""
    query = match_query(q)
    if query is None:
        return None
    try:
        return db.execute(
            "SELECT snapshot_id FROM page_text WHERE page_text MATCH ?", (query,)
        ).fetchall()
    except sqlite3.Error as exc:
        return repr(exc)


@pytest.mark.parametrize(
    "q",
    [
        '"',
        '""',
        "title:x",
        "NEAR(a b)",
        "*",
        "AND",
        "OR",
        "NOT",
        "-x",
        "^x",
        "a:b",
        "(",
        ")",
        "{",
        "a OR b NOT c",
        "x" * 200,
        "🙂 emoji",
        "_ a_b",
        "\u0301",
        "-- ?? !!",
        "a" * 50 + " " + "b " * 30,
    ],
)
def test_hostile_queries_never_raise(fts, q):
    assert found(fts, q) is None or isinstance(found(fts, q), list)


@pytest.mark.parametrize(
    "q",
    [
        "area-preserving",  # a phrase of its tokens
        "runni",  # the last token is a prefix
        "linear algebra",
        "SHEARS",
        "x\u200bx",  # the index drops format characters, so the query must too
        "a\x00b",  # a NUL ended the quoted string: an SQLite error, then a 500
        'map "area',
    ],
)
def test_queries_match_what_the_index_holds(fts, q):
    assert found(fts, q) == [("s",)]


def test_snippet_parts_are_plain_text_and_tolerate_unbalanced_marks():
    assert snippet_parts(f"a {MARK}hit{END} <b>c{END}d{MARK}") == [
        {"text": "a ", "hit": False},
        {"text": "hit", "hit": True},
        {"text": " <b>c", "hit": False},
        {"text": "d", "hit": False},
    ]
