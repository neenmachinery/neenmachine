"""Focused tests for media configuration validation and overflow-safe capacity math."""

from __future__ import annotations

from pathlib import PurePosixPath

import pytest
from nm_svc_media.config import (
    DEFAULT_JELLYFIN_API_ORIGIN,
    DEFAULT_MEDIA_ROOT,
    DEFAULT_RESERVE_BYTES,
    DEFAULT_STABLE_SECONDS,
    DEFAULT_WARNING_BYTES,
    ENV_JELLYFIN_API_KEY,
    ENV_JELLYFIN_API_ORIGIN,
    ENV_JELLYFIN_WEB_URL,
    ENV_MEDIA_RESERVE_BYTES,
    ENV_MEDIA_ROOT,
    ENV_MEDIA_STABLE_SECONDS,
    ENV_MEDIA_VOLUME_UUID,
    ENV_MEDIA_WARNING_BYTES,
    MAX_INT64,
    evaluate_capacity,
    load_config,
)

SYNTHETIC_UUID = "11111111-2222-4333-8444-555555555555"
SYNTHETIC_WEB_URL = "http://192.0.2.10:8096"  # RFC 5737 TEST-NET (rejected as public!)
PRIVATE_WEB_URL = "http://192.168.50.10:8096"
SYNTHETIC_KEY = "synthetic-jellyfin-key-canary"


def test_defaults_and_blocked_when_required_values_missing():
    cfg = load_config({})
    assert cfg.root == PurePosixPath(DEFAULT_MEDIA_ROOT)
    assert cfg.volume_uuid is None
    assert cfg.reserve_bytes == DEFAULT_RESERVE_BYTES == 214_748_364_800
    assert cfg.warning_bytes == DEFAULT_WARNING_BYTES == 107_374_182_400
    assert cfg.stable_seconds == DEFAULT_STABLE_SECONDS == 120
    assert cfg.jellyfin_api_origin is not None
    assert cfg.jellyfin_api_origin.scheme == "http"
    assert cfg.jellyfin_api_origin.host == "127.0.0.1"
    assert cfg.jellyfin_api_origin.port == 8096
    assert DEFAULT_JELLYFIN_API_ORIGIN == "http://127.0.0.1:8096"
    assert cfg.jellyfin_web_url is None
    assert cfg.jellyfin_web_url_state == "missing"
    assert cfg.jellyfin_api_key is None
    assert cfg.jellyfin_api_key_state == "missing"
    assert not cfg.root_config_valid
    assert cfg.capacity_config_valid
    assert cfg.root_issues == ("volume_uuid_missing",)
    assert "jellyfin_web_url_missing" in cfg.jellyfin_issues
    assert "jellyfin_api_key_missing" in cfg.jellyfin_issues


def test_warning_bytes_uses_canonical_name_only_no_alias():
    cfg = load_config({"NM_MEDIA_RESERVE_WARN_BYTES": "12345"})
    assert cfg.warning_bytes == DEFAULT_WARNING_BYTES

    cfg_canonical = load_config({ENV_MEDIA_WARNING_BYTES: "0"})
    assert cfg_canonical.warning_bytes == 0
    assert cfg_canonical.capacity_issues == ()


@pytest.mark.parametrize(
    "raw_root",
    [
        "/",
        "Volumes/nm-data/media",
        "/Volumes/nm-data/media/",
        "/Volumes/nm-data/../media",
        "/Volumes/nm-data/./media",
        "//Volumes/nm-data/media",
        "/Volumes//nm-data/media",
        "/Volumes/nm-data\\media",
        " /Volumes/nm-data/media",
        "/Volumes/nm-data/media ",
        "/Volumes/nm-data\x00/media",
        "/Volumes/nm-data\n/media",
    ],
)
def test_invalid_media_root_rejected(raw_root: str):
    cfg = load_config({ENV_MEDIA_ROOT: raw_root, ENV_MEDIA_VOLUME_UUID: SYNTHETIC_UUID})
    assert cfg.root is None
    assert not cfg.root_config_valid
    assert "root_path_invalid" in cfg.root_issues


@pytest.mark.parametrize(
    ("raw_uuid", "expected"),
    [
        (
            "11111111-2222-4333-8444-555555555555",
            "11111111-2222-4333-8444-555555555555",
        ),
        (
            "abcdef01-2345-6789-abcd-ef0123456789",
            "ABCDEF01-2345-6789-ABCD-EF0123456789",
        ),
    ],
)
def test_valid_volume_uuid_normalized_uppercase(raw_uuid: str, expected: str):
    cfg = load_config({ENV_MEDIA_VOLUME_UUID: raw_uuid})
    assert cfg.volume_uuid == expected
    assert cfg.root_config_valid


@pytest.mark.parametrize(
    "raw_uuid",
    [
        "not-a-uuid",
        "11111111222243338444555555555555",
        "11111111-2222-4333-8444-55555555555Z",
        " 11111111-2222-4333-8444-555555555555",
        "11111111-2222-4333-8444-555555555555\n",
    ],
)
def test_invalid_volume_uuid_rejected(raw_uuid: str):
    cfg = load_config({ENV_MEDIA_VOLUME_UUID: raw_uuid})
    assert cfg.volume_uuid is None
    assert "volume_uuid_invalid" in cfg.root_issues


@pytest.mark.parametrize(
    ("env_key", "raw_val", "expected_issue"),
    [
        (ENV_MEDIA_RESERVE_BYTES, "0", "reserve_bytes_invalid"),
        (ENV_MEDIA_RESERVE_BYTES, "-1", "reserve_bytes_invalid"),
        (ENV_MEDIA_RESERVE_BYTES, str(MAX_INT64 + 1), "reserve_bytes_invalid"),
        (ENV_MEDIA_RESERVE_BYTES, "+100", "reserve_bytes_invalid"),
        (ENV_MEDIA_RESERVE_BYTES, "1_000", "reserve_bytes_invalid"),
        (ENV_MEDIA_RESERVE_BYTES, "0x10", "reserve_bytes_invalid"),
        (ENV_MEDIA_RESERVE_BYTES, "100 ", "reserve_bytes_invalid"),
        (ENV_MEDIA_RESERVE_BYTES, "\u0661\u0660\u0660", "reserve_bytes_invalid"),
        (ENV_MEDIA_WARNING_BYTES, "-1", "warning_bytes_invalid"),
        (ENV_MEDIA_WARNING_BYTES, str(MAX_INT64 + 1), "warning_bytes_invalid"),
        (ENV_MEDIA_WARNING_BYTES, "+0", "warning_bytes_invalid"),
        (ENV_MEDIA_WARNING_BYTES, "1_000", "warning_bytes_invalid"),
        (ENV_MEDIA_STABLE_SECONDS, "29", "stable_seconds_invalid"),
        (ENV_MEDIA_STABLE_SECONDS, "3601", "stable_seconds_invalid"),
        (ENV_MEDIA_STABLE_SECONDS, "0", "stable_seconds_invalid"),
        (ENV_MEDIA_STABLE_SECONDS, "-30", "stable_seconds_invalid"),
        (ENV_MEDIA_STABLE_SECONDS, "120.0", "stable_seconds_invalid"),
    ],
)
def test_integer_bounds_reject_invalid_values(
    env_key: str, raw_val: str, expected_issue: str
):
    cfg = load_config({env_key: raw_val})
    assert expected_issue in cfg.capacity_issues
    assert not cfg.capacity_config_valid


def test_integer_bounds_accept_extremes():
    cfg = load_config(
        {
            ENV_MEDIA_RESERVE_BYTES: "1",
            ENV_MEDIA_WARNING_BYTES: "0",
            ENV_MEDIA_STABLE_SECONDS: "30",
        }
    )
    assert cfg.reserve_bytes == 1
    assert cfg.warning_bytes == 0
    assert cfg.stable_seconds == 30
    assert cfg.capacity_config_valid

    cfg_max = load_config(
        {
            ENV_MEDIA_RESERVE_BYTES: str(MAX_INT64),
            ENV_MEDIA_WARNING_BYTES: str(MAX_INT64),
            ENV_MEDIA_STABLE_SECONDS: "3600",
        }
    )
    assert cfg_max.reserve_bytes == MAX_INT64
    assert cfg_max.warning_bytes == MAX_INT64
    assert cfg_max.stable_seconds == 3600
    assert cfg_max.capacity_config_valid


@pytest.mark.parametrize(
    ("raw_origin", "expected_tuple"),
    [
        ("http://127.0.0.1:8096", ("http", "127.0.0.1", 8096)),
        ("https://127.0.0.1:8920", ("https", "127.0.0.1", 8920)),
        ("http://127.0.0.1", ("http", "127.0.0.1", 80)),
        ("https://127.0.0.1", ("https", "127.0.0.1", 443)),
        ("http://[::1]:8096", ("http", "::1", 8096)),
        ("http://localhost:8096", ("http", "localhost", 8096)),
        ("HTTP://LOCALHOST:8096", ("http", "localhost", 8096)),
    ],
)
def test_jellyfin_api_origin_accepts_lexical_loopback(
    raw_origin: str, expected_tuple: tuple[str, str, int]
):
    cfg = load_config({ENV_JELLYFIN_API_ORIGIN: raw_origin})
    assert cfg.jellyfin_api_origin is not None
    assert (
        cfg.jellyfin_api_origin.scheme,
        cfg.jellyfin_api_origin.host,
        cfg.jellyfin_api_origin.port,
    ) == expected_tuple
    assert "jellyfin_api_origin_invalid" not in cfg.jellyfin_issues


@pytest.mark.parametrize(
    "raw_origin",
    [
        "http://192.168.1.50:8096",
        "http://100.64.0.10:8096",
        "http://0.0.0.0:8096",
        "http://example.invalid:8096",
        "http://user:pass@127.0.0.1:8096",
        "http://127.0.0.1:8096/",
        "http://127.0.0.1:8096/api",
        "http://127.0.0.1:8096?x=1",
        "http://127.0.0.1:8096#frag",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:",
        "ftp://127.0.0.1:8096",
        "http://127.0.0.1:8096\\@evil.invalid",
        "http://[localhost]:8096",
    ],
)
def test_jellyfin_api_origin_rejects_non_loopback_or_malformed(raw_origin: str):
    cfg = load_config({ENV_JELLYFIN_API_ORIGIN: raw_origin})
    assert cfg.jellyfin_api_origin is None
    assert "jellyfin_api_origin_invalid" in cfg.jellyfin_issues


@pytest.mark.parametrize(
    "raw_url",
    [
        "http://192.168.1.20:8096",
        "http://10.0.0.5:8096/web/",
        "http://172.16.4.2:8096",
        "http://100.64.1.2:8096",
        "https://[fd7a:115c:a1e0::1]:8920",
        "https://node.example.ts.net:8920",
        "http://mediahost.local:8096",
        "http://mediahost.home.arpa:8096",
        "http://mediahost.lan:8096",
        "http://mediahost:8096",
        "http://localhost:8096",
        "http://127.0.0.1:8096",
    ],
)
def test_jellyfin_web_url_accepts_private_urls(raw_url: str):
    cfg = load_config({ENV_JELLYFIN_WEB_URL: raw_url})
    assert cfg.jellyfin_web_url == raw_url
    assert cfg.jellyfin_web_url_state == "configured"
    assert "jellyfin_web_url_invalid" not in cfg.jellyfin_issues


@pytest.mark.parametrize(
    "raw_url",
    [
        SYNTHETIC_WEB_URL,
        "https://8.8.8.8:8096",
        "http://0.0.0.0:8096",
        "https://jellyfin.example.com",
        "http://user:pass@192.168.1.20:8096",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "http://192.168.1.20:8096\n",
        "http://192.168.1.20:99999",
        "http://192.168.1.20:8096\\bad",
    ],
)
def test_jellyfin_web_url_rejects_public_or_unsafe_urls(raw_url: str):
    cfg = load_config({ENV_JELLYFIN_WEB_URL: raw_url})
    assert cfg.jellyfin_web_url is None
    assert cfg.jellyfin_web_url_state == "invalid"
    assert "jellyfin_web_url_invalid" in cfg.jellyfin_issues


def test_config_repr_redacts_all_private_values():
    cfg = load_config(
        {
            ENV_MEDIA_ROOT: "/Volumes/synthetic-vault-canary/media",
            ENV_MEDIA_VOLUME_UUID: SYNTHETIC_UUID,
            ENV_JELLYFIN_API_ORIGIN: "http://127.0.0.1:8096",
            ENV_JELLYFIN_WEB_URL: PRIVATE_WEB_URL,
            ENV_JELLYFIN_API_KEY: SYNTHETIC_KEY,
        }
    )
    rendered = repr(cfg)
    assert "/Volumes/synthetic-vault-canary/media" not in rendered
    assert SYNTHETIC_UUID not in rendered
    assert "127.0.0.1:8096" not in rendered
    assert PRIVATE_WEB_URL not in rendered
    assert SYNTHETIC_KEY not in rendered


def test_capacity_exact_boundaries_and_overflow_safety():
    reserve = DEFAULT_RESERVE_BYTES
    warning = DEFAULT_WARNING_BYTES

    at_warn = evaluate_capacity(reserve + warning, reserve, warning)
    assert at_warn.state == "ready"
    assert at_warn.headroom_bytes == warning
    assert at_warn.reason is None

    one_below_warn = evaluate_capacity(reserve + warning - 1, reserve, warning)
    assert one_below_warn.state == "warning"
    assert one_below_warn.headroom_bytes == warning - 1
    assert one_below_warn.reason == "below_warning"

    exact_reserve = evaluate_capacity(reserve, reserve, warning)
    assert exact_reserve.state == "warning"
    assert exact_reserve.headroom_bytes == 0
    assert exact_reserve.reason == "below_warning"

    exact_reserve_zero_warn = evaluate_capacity(reserve, reserve, 0)
    assert exact_reserve_zero_warn.state == "ready"
    assert exact_reserve_zero_warn.headroom_bytes == 0

    one_below_reserve = evaluate_capacity(reserve - 1, reserve, warning)
    assert one_below_reserve.state == "blocked"
    assert one_below_reserve.headroom_bytes == 0
    assert one_below_reserve.reason == "below_reserve"

    # Overflow-safe check with MAX_INT64 reserve and MAX_INT64 warning band.
    huge_warn = evaluate_capacity(MAX_INT64, MAX_INT64, MAX_INT64)
    assert huge_warn.state == "warning"
    assert huge_warn.headroom_bytes == 0

    huge_blocked = evaluate_capacity(MAX_INT64 - 1, MAX_INT64, MAX_INT64)
    assert huge_blocked.state == "blocked"
    assert huge_blocked.headroom_bytes == 0

    unknown = evaluate_capacity(None, reserve, warning)
    assert unknown.state == "unknown"
    assert unknown.headroom_bytes is None
