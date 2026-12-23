"""Focused table-matrix tests for filename parsing, Jellyfin matching, and target naming."""

from __future__ import annotations

import json
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from nm_svc_media.config import (
    ENV_JELLYFIN_API_KEY,
    ENV_JELLYFIN_API_ORIGIN,
    load_config,
)
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinMovieMatch,
    JellyfinSearchResult,
)
from nm_svc_media.matching import (
    MAX_COMPONENT_BYTES,
    build_library_target,
    decide_jellyfin_match,
    extract_subtitle_suffix,
    normalize_match_title,
    parse_movie_filename,
)

CANARY_API_KEY = "canary-search-token-8888"


@pytest.mark.parametrize(
    ("filename", "expected_title", "expected_year"),
    [
        # Explicit year forms: (YYYY), [YYYY], .YYYY., ' YYYY ', end-of-stem.
        ("Amber Horizon (2001).mkv", "Amber Horizon", 2001),
        ("Amber Horizon [2001].mp4", "Amber Horizon", 2001),
        ("Amber.Horizon.2001.1080p.BluRay.x264.mkv", "Amber Horizon", 2001),
        ("Amber.Horizon.2001.mkv", "Amber Horizon", 2001),
        ("Amber Horizon 2001 1080p BluRay.mkv", "Amber Horizon", 2001),
        ("Amber Horizon 2001.mkv", "Amber Horizon", 2001),
        ("Amber.Horizon.(2001).1080p.WEB-DL.mkv", "Amber Horizon", 2001),
        ("Amber.Horizon.[2001].mkv", "Amber Horizon", 2001),
        # Year bounds relative to current_year=2026 (plausible: 1888..2027).
        ("Early Reel (1887).mkv", "Early Reel (1887)", None),
        ("Early Reel (1888).mkv", "Early Reel", 1888),
        ("Future Reel (2026).mkv", "Future Reel", 2026),
        ("Next Year Reel (2027).mkv", "Next Year Reel", 2027),
        ("Too Far Reel (2028).mkv", "Too Far Reel (2028)", None),
        # Rightmost plausible year selection & numeric titles.
        ("1917 (2019).mkv", "1917", 2019),
        ("1984 (1984).mkv", "1984", 1984),
        ("Orbit 2049 (2017).mkv", "Orbit 2049", 2017),
        ("Signal 1995 (2001).mkv", "Signal 1995", 2001),
        ("Signal (2001) [2099].mkv", "Signal [2099]", 2001),
        ("Signal (2001) [1080p].mkv", "Signal", 2001),
        ("Signal.1999.2005.1080p.mkv", "Signal 1999", 2005),
        # No year -> year=None (review).
        ("1917.mkv", "1917", None),
        ("Amber.Horizon.1080p.BluRay.x264.mkv", "Amber Horizon", None),
        ("Amber_Horizon_2001_1080p.mkv", "Amber Horizon 2001", None),
        # Missing title -> title=None (review).
        ("(2001).mkv", None, 2001),
        ("[2001].mkv", None, 2001),
        ("1080p.BluRay.x264.2001.mkv", None, 2001),
        # Safe release-tag allowlist and separator cleanup.
        (
            "Glass.Harbor.1080p.WEB-DL.H.264.AAC5.1.2014.mkv",
            "Glass Harbor",
            2014,
        ),
        (
            "Glass.Harbor.2160p.UHD.BluRay.HEVC.10bit.HDR10.DTS.HD.MA.5.1.mkv",
            "Glass Harbor",
            None,
        ),
        (
            "Glass Harbor [1080p] [BluRay] (2014).mkv",
            "Glass Harbor",
            2014,
        ),
        (
            "Unrated Signal (2005).mkv",  # Non-trailing word preserved!
            "Unrated Signal",
            2005,
        ),
        (
            "Northward_Signal (2010).m4v",
            "Northward Signal",
            2010,
        ),
        # Unicode (NFC/NFD) and punctuation.
        (
            unicodedata.normalize("NFD", "Café de Lumière (2011).mkv"),
            unicodedata.normalize("NFC", "Café de Lumière"),
            2011,
        ),
        ("Mr. Meridian (2009).mkv", "Mr. Meridian", 2009),
        ("Silent Lantern - Return! (2016).mkv", "Silent Lantern - Return!", 2016),
        ("石英の港 (2022).mkv", "石英の港", 2022),
    ],
)
def test_parse_movie_filename_matrix(
    filename: str, expected_title: str | None, expected_year: int | None
):
    parsed = parse_movie_filename(filename, current_year=2026)
    assert parsed.title == expected_title
    assert parsed.year == expected_year


@pytest.mark.parametrize(
    ("left", "right", "should_equal"),
    [
        ("Amber Horizon", "amber horizon", True),
        (
            unicodedata.normalize("NFC", "Café de Lumière"),
            unicodedata.normalize("NFD", "cafe\u0301 de lumie\u0300re"),
            True,
        ),
        ("Mr. Meridian", "Mr Meridian", True),
        ("Signal: Return", "Signal - Return", True),
        ("Ocean's Compass", "Oceans Compass", True),
        ("Ocean’s Compass", "Oceans Compass", True),
        ("Amber Horizon", "Amber Horizon 2", False),
        ("Amber Horizon", "The Amber Horizon", False),
        ("Signal", "Signal Returns", False),
    ],
)
def test_normalize_match_title_matrix(left: str, right: str, should_equal: bool):
    assert (normalize_match_title(left) == normalize_match_title(right)) is should_equal


@pytest.mark.parametrize(
    ("label", "filename", "search_result", "expected_matched", "expected_reason"),
    [
        (
            "missing_title",
            "(2001).mkv",
            JellyfinSearchResult(ok=True, items=()),
            False,
            "title_missing",
        ),
        (
            "missing_year",
            "Amber Horizon.mkv",
            JellyfinSearchResult(ok=True, items=()),
            False,
            "year_missing",
        ),
        (
            "provider_outage",
            "Amber Horizon (2001).mkv",
            JellyfinSearchResult(ok=False, reason="jellyfin_unreachable"),
            False,
            "metadata_unavailable",
        ),
        (
            "zero_results",
            "Amber Horizon (2001).mkv",
            JellyfinSearchResult(ok=True, items=()),
            False,
            "no_match",
        ),
        (
            "wrong_year_only",
            "Amber Horizon (2001).mkv",
            JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Amber Horizon", year=2002),),
            ),
            False,
            "no_match",
        ),
        (
            "single_exact_match_among_non_exact",
            "Signal - Return (2016).mkv",
            JellyfinSearchResult(
                ok=True,
                items=(
                    JellyfinMovieMatch(
                        title="Signal: Return",
                        year=2016,
                        provider_kind="tmdb",
                        provider_id="42",
                    ),
                    JellyfinMovieMatch(title="Signal: Return", year=2020),
                    JellyfinMovieMatch(title="Signal: Return II", year=2016),
                ),
            ),
            True,
            None,
        ),
        (
            "multiple_exact_matches_ambiguous",
            "Amber Horizon (2001).mkv",
            JellyfinSearchResult(
                ok=True,
                items=(
                    JellyfinMovieMatch(
                        title="Amber Horizon",
                        year=2001,
                        provider_kind="tmdb",
                        provider_id="101",
                    ),
                    JellyfinMovieMatch(
                        title="Amber Horizon",
                        year=2001,
                        provider_kind="tmdb",
                        provider_id="202",
                    ),
                ),
            ),
            False,
            "ambiguous_match",
        ),
    ],
)
def test_decide_jellyfin_match_matrix(
    label: str,
    filename: str,
    search_result: JellyfinSearchResult,
    expected_matched: bool,
    expected_reason: str | None,
):
    del label
    parsed = parse_movie_filename(filename, current_year=2026)
    outcome = decide_jellyfin_match(parsed, search_result)
    assert outcome.matched is expected_matched
    assert outcome.review_reason == expected_reason


@pytest.mark.parametrize(
    ("video_stem", "sub_stem", "expected_suffix"),
    [
        ("Amber.2001", "Amber.2001", ""),
        ("Amber.2001", "Amber.2001.en", ".en"),
        ("Amber.2001", "Amber.2001.en.forced", ".en.forced"),
        ("Amber.2001", "Amber.2001.pt-BR.sdh", ".pt-BR.sdh"),
        ("Amber.2001", "Amber.2001.en_US.default", ".en_US.default"),
        ("Amber.2001", "Amber.2001..en", None),
        ("Amber.2001", "Amber.2001.", None),
        ("Amber.2001", "Amber.2001.a.b.c.d.e", None),  # > 4 segments
        ("Amber.2001", "Amber.2001.en/bad", None),
        ("Amber.2001", "Amber.2001.en\x00bad", None),
        ("Amber.2001", "Amber.2001.-bad", None),
        ("Amber.2001", "Amber.2001." + "a" * 70, None),
        ("Amber.2001", "Other.2001.en", None),
    ],
)
def test_extract_subtitle_suffix_matrix(
    video_stem: str, sub_stem: str, expected_suffix: str | None
):
    assert extract_subtitle_suffix(video_stem, sub_stem) == expected_suffix


def test_build_library_target_normalization_unsafe_rejection_and_capping():
    # Happy path with NFC normalization and safe subtitle suffixes.
    plan, err = build_library_target(
        title=unicodedata.normalize("NFD", "Café   de  Lumière"),
        year=2011,
        video_basename="cafe.2011.MKV",
        subtitle_basenames=["cafe.2011.SRT", "cafe.2011.en.forced.VTT"],
        current_year=2026,
    )
    assert err is None and plan is not None
    assert plan.normalized_title == unicodedata.normalize("NFC", "Café de Lumière")
    assert plan.folder_name == "Café de Lumière (2011)"
    assert plan.target_dir_relpath == "Movies/Café de Lumière (2011)"
    assert (
        plan.target_relpath
        == "Movies/Café de Lumière (2011)/Café de Lumière (2011).mkv"
    )
    dest_map = {m.source_basename: m.dest_basename for m in plan.members}
    assert dest_map == {
        "cafe.2011.MKV": "Café de Lumière (2011).mkv",
        "cafe.2011.SRT": "Café de Lumière (2011).srt",
        "cafe.2011.en.forced.VTT": "Café de Lumière (2011).en.forced.vtt",
    }

    # Unsafe titles rejected.
    for bad_title in (
        "",
        "   ",
        ".",
        "..",
        ".hidden",
        "Bad/Title",
        "Bad\\Title",
        "Bad\x00Title",
        "Bad\nTitle",
        "Bad\u202eTitle",
        "bad\ud800title",
        "bad\udffftitle",
        "bad\udc00\ud800title",
    ):
        bad_plan, bad_err = build_library_target(
            title=bad_title,
            year=2001,
            video_basename="sample.mkv",
            current_year=2026,
        )
        assert bad_plan is None
        assert bad_err == "title_missing"

    # Duplicate case-insensitive destination subtitle names rejected.
    dup_plan, dup_err = build_library_target(
        title="Amber Horizon",
        year=2001,
        video_basename="amber.mkv",
        subtitle_basenames=["amber.en.srt", "amber.EN.SRT"],
        current_year=2026,
    )
    assert dup_plan is None
    assert dup_err == "name_collision"

    # Long ASCII and multibyte UTF-8 titles capped cleanly within 255 UTF-8 bytes.
    for long_title in ("A" * 300, "港" * 120):
        capped_plan, capped_err = build_library_target(
            title=long_title,
            year=2020,
            video_basename="long.mkv",
            subtitle_basenames=["long.zh-Hans.forced.srt"],
            current_year=2026,
        )
        assert capped_err is None and capped_plan is not None
        assert len(capped_plan.folder_name.encode("utf-8")) <= MAX_COMPONENT_BYTES
        for member in capped_plan.members:
            assert len(member.dest_basename.encode("utf-8")) <= MAX_COMPONENT_BYTES
        assert len(capped_plan.normalized_title) <= 255


def test_jellyfin_search_movies_loopback_protocol_and_outages(monkeypatch):
    captured_requests: list[tuple[str, str | None, dict]] = []
    mode: dict = {"status": 200, "delay": 0.0, "body": b"[]"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured_requests.append(
                (
                    self.path,
                    self.headers.get("Authorization"),
                    json.loads(raw.decode("utf-8")),
                )
            )
            if mode["delay"]:
                time.sleep(mode["delay"])
            self.send_response(mode["status"])
            if 300 <= mode["status"] < 400:
                self.send_header("Location", "http://127.0.0.1:9/redirect")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(mode["body"])

        def log_message(self, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    try:
        cfg = load_config(
            {
                ENV_JELLYFIN_API_ORIGIN: f"http://127.0.0.1:{port}",
                ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
            }
        )
        client = JellyfinClient(timeout=0.3)

        # 1. Valid response with provider IDs.
        mode["body"] = json.dumps(
            [
                {
                    "Name": "Amber Horizon",
                    "ProductionYear": 2001,
                    "SearchProviderName": "TheMovieDb",
                    "ProviderIds": {"Tmdb": "9001", "Imdb": "tt0009001"},
                }
            ]
        ).encode("utf-8")
        res = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res.ok is True
        assert res.reason is None
        assert len(res.items) == 1
        assert res.items[0] == JellyfinMovieMatch(
            title="Amber Horizon",
            year=2001,
            provider_kind="tmdb",
            provider_id="9001",
        )
        assert captured_requests[-1] == (
            "/Items/RemoteSearch/Movie",
            f'MediaBrowser Token="{CANARY_API_KEY}"',
            {
                "SearchInfo": {"Name": "Amber Horizon", "Year": 2001},
                "IncludeDisabledProviders": False,
            },
        )

        # 2. 401 auth failure.
        mode["status"] = 401
        res_401 = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res_401 == JellyfinSearchResult(ok=False, reason="jellyfin_auth_failed")

        # 3. 302 redirect rejected without following.
        mode["status"] = 302
        res_302 = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res_302 == JellyfinSearchResult(
            ok=False, reason="jellyfin_redirect_rejected"
        )

        # 4. 500 server error; raw body never leaked.
        mode["status"] = 500
        mode["body"] = b'{"error":"private-body-canary"}'
        res_500 = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res_500 == JellyfinSearchResult(ok=False, reason="jellyfin_http_error")
        assert "private-body-canary" not in repr(res_500)
        assert CANARY_API_KEY not in repr(res_500)

        # 5. Invalid JSON response.
        mode["status"] = 200
        mode["body"] = b"not-json"
        res_bad = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res_bad == JellyfinSearchResult(
            ok=False, reason="jellyfin_invalid_response"
        )

        # 6. Timeout.
        mode["body"] = b"[]"
        mode["delay"] = 0.6
        res_timeout = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res_timeout == JellyfinSearchResult(ok=False, reason="jellyfin_timeout")

        # 7. Missing API key.
        unconfigured = load_config(
            {ENV_JELLYFIN_API_ORIGIN: f"http://127.0.0.1:{port}"}
        )
        res_unconf = client.search_movies(
            unconfigured, title="Amber Horizon", year=2001
        )
        assert res_unconf == JellyfinSearchResult(
            ok=False, reason="jellyfin_api_key_missing"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_jellyfin_search_parses_full_bounded_response_past_50_items(monkeypatch):
    mode: dict = {"body": b"[]"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(mode["body"])

        def log_message(self, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    try:
        cfg = load_config(
            {
                ENV_JELLYFIN_API_ORIGIN: f"http://127.0.0.1:{port}",
                ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
            }
        )
        client = JellyfinClient(timeout=1.0)
        parsed = parse_movie_filename("Amber Horizon (2001).mkv", current_year=2026)

        # 51 entries with exact matches at indices 0 and 50 must not falsely prove uniqueness.
        entries_ambiguous = [
            {
                "Name": "Amber Horizon",
                "ProductionYear": 2001,
                "ProviderIds": {"Tmdb": "100"},
            },
            *[
                {
                    "Name": f"Unrelated Entry {idx}",
                    "ProductionYear": 2001,
                    "ProviderIds": {"Tmdb": str(1000 + idx)},
                }
                for idx in range(1, 50)
            ],
            {
                "Name": "Amber Horizon",
                "ProductionYear": 2001,
                "ProviderIds": {"Tmdb": "200"},
            },
        ]
        mode["body"] = json.dumps(entries_ambiguous).encode("utf-8")
        res_amb = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res_amb.ok is True
        assert len(res_amb.items) == 51
        outcome_amb = decide_jellyfin_match(parsed, res_amb)
        assert outcome_amb.matched is False
        assert outcome_amb.review_reason == "ambiguous_match"

        # 51 entries with the sole exact match at index 50 must still be found.
        entries_tail_unique = [
            *[
                {
                    "Name": f"Unrelated Entry {idx}",
                    "ProductionYear": 2001,
                    "ProviderIds": {"Tmdb": str(2000 + idx)},
                }
                for idx in range(50)
            ],
            {
                "Name": "Amber Horizon",
                "ProductionYear": 2001,
                "ProviderIds": {"Tmdb": "300"},
            },
        ]
        mode["body"] = json.dumps(entries_tail_unique).encode("utf-8")
        res_unique = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res_unique.ok is True
        assert len(res_unique.items) == 51
        outcome_unique = decide_jellyfin_match(parsed, res_unique)
        assert outcome_unique.matched is True
        assert outcome_unique.match is not None
        assert outcome_unique.match.provider_id == "300"

        # Responses exceeding the 512 KiB byte bound fail the whole search to review.
        oversized_entries = [
            {"Name": f"Oversized Filler Title {idx:05d}", "ProductionYear": 2001}
            for idx in range(12000)
        ]
        mode["body"] = json.dumps(oversized_entries).encode("utf-8")
        assert len(mode["body"]) > 512 * 1024
        res_large = client.search_movies(cfg, title="Amber Horizon", year=2001)
        assert res_large == JellyfinSearchResult(
            ok=False, reason="jellyfin_response_too_large"
        )
        outcome_large = decide_jellyfin_match(parsed, res_large)
        assert outcome_large.matched is False
        assert outcome_large.review_reason == "metadata_unavailable"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    ("filename", "base_title", "year", "expect_diff_norm"),
    [
        ("Amber Horizon (1982) Final Cut.mkv", "Amber Horizon", 1982, True),
        ("Glass Harbor (1979) fan edit.mkv", "Glass Harbor", 1979, True),
        ("Silent Lantern (2001) Director's Cut.mkv", "Silent Lantern", 2001, True),
        (
            "Copper Meridian (2005) Unrelated Trailing Text.mkv",
            "Copper Meridian",
            2005,
            True,
        ),
        ("Velvet Compass (2010) [Fan Edit].mkv", "Velvet Compass", 2010, True),
        (
            "Northward Signal (2012) Final Cut 1080p BluRay.mkv",
            "Northward Signal",
            2012,
            True,
        ),
        (
            "Amber.Horizon.2001.Special.Edition.1080p.mkv",
            "Amber Horizon",
            2001,
            True,
        ),
        ("Amber Horizon (2001) 1080p-RELEASEGRP.mkv", "Amber Horizon", 2001, True),
        ("Amber Horizon (2001) !!!.mkv", "Amber Horizon", 2001, False),
    ],
)
def test_post_year_non_allowlisted_trailing_text_prevents_auto_match(
    filename: str, base_title: str, year: int, expect_diff_norm: bool
):
    parsed = parse_movie_filename(filename, current_year=2026)
    search_result = JellyfinSearchResult(
        ok=True,
        items=(
            JellyfinMovieMatch(
                title=base_title, year=year, provider_kind="tmdb", provider_id="77"
            ),
        ),
    )
    outcome = decide_jellyfin_match(parsed, search_result)
    assert outcome.matched is False
    assert outcome.review_reason == "no_match"
    if expect_diff_norm:
        assert parsed.normalized_match_title != normalize_match_title(base_title)


@pytest.mark.parametrize(
    ("filename", "expected_title", "expected_year"),
    [
        ("Amber Horizon (2001) 1080p BluRay.mkv", "Amber Horizon", 2001),
        ("Amber Horizon (2001) [1080p] [BluRay].mkv", "Amber Horizon", 2001),
        ("Amber Horizon (2001) (1080p WEB-DL).mkv", "Amber Horizon", 2001),
        ("Amber.Horizon.2001.1080p.BluRay.x264.mkv", "Amber Horizon", 2001),
        ("Amber Horizon (2001) - 1080p - Remastered.mkv", "Amber Horizon", 2001),
        ("Amber Horizon (2001) Extended.mkv", "Amber Horizon", 2001),
        (
            "Amber.Horizon.2001.2160p.UHD.BluRay.HEVC.10bit.HDR10.DTS.HD.MA.5.1.mkv",
            "Amber Horizon",
            2001,
        ),
    ],
)
def test_post_year_allowlisted_release_tags_still_auto_match(
    filename: str, expected_title: str, expected_year: int
):
    parsed = parse_movie_filename(filename, current_year=2026)
    assert parsed.title == expected_title
    assert parsed.year == expected_year
    outcome = decide_jellyfin_match(
        parsed,
        JellyfinSearchResult(
            ok=True,
            items=(
                JellyfinMovieMatch(
                    title=expected_title,
                    year=expected_year,
                    provider_kind="tmdb",
                    provider_id="88",
                ),
            ),
        ),
    )
    assert outcome.matched is True
    assert outcome.review_reason is None
