"""Environment configuration parsing and capacity policy for the media service.

Parsing is pure and never touches the filesystem or makes network calls.
Sensitive or host-private values (volume UUID, root path, API origin, web URL,
and API key) are omitted from repr and never placed into error codes or logs.
"""

from __future__ import annotations

import ipaddress
import os
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import urlsplit

DEFAULT_MEDIA_ROOT = "/Volumes/nm-data/media"
DEFAULT_RESERVE_BYTES = 214_748_364_800  # 200 GiB
DEFAULT_WARNING_BYTES = 107_374_182_400  # 100 GiB
DEFAULT_STABLE_SECONDS = 120
DEFAULT_JELLYFIN_API_ORIGIN = "http://127.0.0.1:8096"

MIN_STABLE_SECONDS = 30
MAX_STABLE_SECONDS = 3600
MAX_INT64 = (1 << 63) - 1
MAX_WEB_URL_CHARS = 2048
MAX_API_KEY_CHARS = 512

ENV_MEDIA_ROOT = "NM_MEDIA_ROOT"
ENV_MEDIA_VOLUME_UUID = "NM_MEDIA_VOLUME_UUID"
ENV_MEDIA_RESERVE_BYTES = "NM_MEDIA_RESERVE_BYTES"
ENV_MEDIA_WARNING_BYTES = "NM_MEDIA_WARNING_BYTES"
ENV_MEDIA_STABLE_SECONDS = "NM_MEDIA_STABLE_SECONDS"
ENV_JELLYFIN_API_ORIGIN = "NM_JELLYFIN_API_ORIGIN"
ENV_JELLYFIN_WEB_URL = "NM_JELLYFIN_WEB_URL"
ENV_JELLYFIN_API_KEY = "JELLYFIN_API_KEY"

_BASE10_INT_RE = re.compile(r"^[0-9]+$")
_DEFAULT_SCHEME_PORTS: dict[str, int] = {"http": 80, "https": 443}
_NETLOC_FORBIDDEN_CHARS: tuple[str, ...] = ("@", "\\", "%")
_UUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PRIVATE_HOST_SUFFIXES = (
    ".ts.net",
    ".local",
    ".home.arpa",
    ".lan",
    ".internal",
    ".localhost",
)
_PRIVATE_IPV4_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),  # Tailscale CGNAT
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
)
_PRIVATE_IPV6_NETS = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),  # ULA including Tailscale IPv6
    ipaddress.IPv6Network("fe80::/10"),
)

CredentialState = Literal["configured", "missing", "invalid"]
CapacityState = Literal["ready", "warning", "blocked", "unknown"]


@dataclass(frozen=True, slots=True)
class JellyfinApiOrigin:
    """Validated lexical loopback HTTP/HTTPS origin for server-to-server calls."""

    scheme: Literal["http", "https"] = field(repr=False)
    host: str = field(repr=False)
    port: int = field(repr=False)

    def __repr__(self) -> str:
        return "JellyfinApiOrigin(<redacted>)"


@dataclass(frozen=True, slots=True)
class CapacityAssessment:
    """Overflow-safe capacity evaluation against reserve and warning thresholds."""

    state: CapacityState
    free_bytes: int | None
    reserve_bytes: int | None
    warning_bytes: int | None
    headroom_bytes: int | None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class MediaConfig:
    """Parsed media configuration. Blocked-by-default when required inputs are absent."""

    root: PurePosixPath | None = field(repr=False)
    volume_uuid: str | None = field(repr=False)
    reserve_bytes: int | None
    warning_bytes: int | None
    stable_seconds: int | None
    jellyfin_api_origin: JellyfinApiOrigin | None = field(repr=False)
    jellyfin_web_url: str | None = field(repr=False)
    jellyfin_web_url_state: CredentialState
    jellyfin_api_key: str | None = field(repr=False)
    jellyfin_api_key_state: CredentialState
    root_issues: tuple[str, ...]
    capacity_issues: tuple[str, ...]
    jellyfin_issues: tuple[str, ...]

    @property
    def all_issues(self) -> tuple[str, ...]:
        return (*self.root_issues, *self.capacity_issues, *self.jellyfin_issues)

    @property
    def root_config_valid(self) -> bool:
        return (
            not self.root_issues
            and self.root is not None
            and self.volume_uuid is not None
        )

    @property
    def capacity_config_valid(self) -> bool:
        return (
            not self.capacity_issues
            and self.reserve_bytes is not None
            and self.warning_bytes is not None
            and self.stable_seconds is not None
        )


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _has_whitespace(value: str) -> bool:
    return any(ch.isspace() for ch in value)


def parse_media_root(raw: str | None) -> tuple[PurePosixPath | None, str | None]:
    """Validate an absolute POSIX-normalized non-root media directory path."""
    value = DEFAULT_MEDIA_ROOT if raw is None or raw == "" else raw
    if _has_control_chars(value) or value != value.strip():
        return None, "root_path_invalid"
    if not value.startswith("/") or value == "/":
        return None, "root_path_invalid"
    if "//" in value or "\\" in value:
        return None, "root_path_invalid"
    if posixpath.normpath(value) != value:
        return None, "root_path_invalid"
    path = PurePosixPath(value)
    if any(part in {".", "..", ""} for part in path.parts[1:]):
        return None, "root_path_invalid"
    return path, None


def parse_volume_uuid(raw: str | None) -> tuple[str | None, str | None]:
    """Validate a required canonical macOS VolumeUUID."""
    if raw is None or raw == "":
        return None, "volume_uuid_missing"
    if _has_control_chars(raw) or not _UUID_RE.fullmatch(raw):
        return None, "volume_uuid_invalid"
    return raw.upper(), None


def parse_bounded_int(
    raw: str | None,
    *,
    default: int,
    minimum: int,
    maximum: int,
    error_code: str,
) -> tuple[int | None, str | None]:
    """Parse a strict base-10 integer within [minimum, maximum]."""
    if raw is None or raw == "":
        return default, None
    if not raw.isascii() or _BASE10_INT_RE.fullmatch(raw) is None:
        return None, error_code
    value = int(raw, 10)
    if value < minimum or value > maximum:
        return None, error_code
    return value, None


def _parse_port(port_text: str | None, *, default_port: int) -> int | None:
    if port_text is None:
        return default_port
    if not port_text.isascii() or _BASE10_INT_RE.fullmatch(port_text) is None:
        return None
    port = int(port_text, 10)
    return port if 1 <= port <= 65535 else None


def _split_bracketed_netloc(netloc: str) -> tuple[str, str | None, bool] | None:
    end = netloc.find("]")
    if end <= 1:
        return None
    rest = netloc[end + 1 :]
    if not rest:
        return netloc[1:end], None, True
    if rest.startswith(":"):
        return netloc[1:end], rest[1:], True
    return None


def _split_netloc(netloc: str) -> tuple[str, str | None, bool] | None:
    if not netloc or any(ch in netloc for ch in _NETLOC_FORBIDDEN_CHARS):
        return None
    if netloc.startswith("["):
        return _split_bracketed_netloc(netloc)
    if "]" in netloc:
        return None
    host, sep, port_text = netloc.partition(":")
    if not host or (sep and ":" in port_text):
        return None
    return host, (port_text if sep else None), False


def _parse_host_and_port(
    netloc: str, *, default_port: int
) -> tuple[str, int, bool] | None:
    """Strictly parse host[:port] without userinfo, backslashes, or percent-escapes."""
    split = _split_netloc(netloc)
    if split is None:
        return None
    host, port_text, bracketed = split
    port = _parse_port(port_text, default_port=default_port)
    if port is None:
        return None
    return host, port, bracketed


def _has_forbidden_url_chars(value: str, *, origin_only: bool) -> bool:
    if (
        len(value) > MAX_WEB_URL_CHARS
        or _has_control_chars(value)
        or _has_whitespace(value)
        or "\\" in value
    ):
        return True
    return origin_only and ("?" in value or "#" in value)


def _parse_http_url(
    value: str, *, origin_only: bool
) -> tuple[Literal["http", "https"], str, int, bool] | None:
    if _has_forbidden_url_chars(value, origin_only=origin_only):
        return None
    try:
        parts = urlsplit(value)
        has_creds = parts.username is not None or parts.password is not None
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    default_port = _DEFAULT_SCHEME_PORTS.get(scheme)
    if default_port is None or has_creds:
        return None
    if origin_only and (parts.path or parts.query or parts.fragment):
        return None
    parsed_host = _parse_host_and_port(parts.netloc, default_port=default_port)
    if parsed_host is None:
        return None
    host, port, bracketed = parsed_host
    literal_scheme: Literal["http", "https"] = "http" if scheme == "http" else "https"
    return literal_scheme, host, port, bracketed


def parse_jellyfin_api_origin(
    raw: str | None,
) -> tuple[JellyfinApiOrigin | None, str | None]:
    """Validate a lexical loopback HTTP/HTTPS origin without credentials/path/query/fragment."""
    value = DEFAULT_JELLYFIN_API_ORIGIN if raw is None or raw == "" else raw
    parsed = _parse_http_url(value, origin_only=True)
    if parsed is None:
        return None, "jellyfin_api_origin_invalid"
    scheme, host, port, bracketed = parsed
    if host.lower() == "localhost":
        if bracketed:
            return None, "jellyfin_api_origin_invalid"
        return JellyfinApiOrigin(scheme=scheme, host="localhost", port=port), None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None, "jellyfin_api_origin_invalid"
    if not ip.is_loopback or isinstance(ip, ipaddress.IPv6Address) != bracketed:
        return None, "jellyfin_api_origin_invalid"
    return JellyfinApiOrigin(scheme=scheme, host=str(ip), port=port), None


def _is_private_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_unspecified or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in network for network in _PRIVATE_IPV4_NETS)
    return any(ip in network for network in _PRIVATE_IPV6_NETS)


def _is_private_hostname(host: str) -> bool:
    if not host or len(host) > 253 or host.endswith(".") or host.startswith("."):
        return False
    lower = host.lower()
    labels = lower.split(".")
    if any(_DNS_LABEL_RE.fullmatch(label) is None for label in labels):
        return False
    if lower == "localhost" or len(labels) == 1:
        return True
    for suffix in _PRIVATE_HOST_SUFFIXES:
        if lower.endswith(suffix) and len(lower) > len(suffix):
            return True
    return False


def _is_valid_private_host(host: str, *, bracketed: bool) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return not bracketed and _is_private_hostname(host)
    return isinstance(ip, ipaddress.IPv6Address) == bracketed and _is_private_ip(ip)


def parse_jellyfin_web_url(
    raw: str | None,
) -> tuple[str | None, CredentialState, str | None]:
    """Validate an absolute private HTTP/HTTPS URL for operator-facing UI navigation."""
    if raw is None or raw == "":
        return None, "missing", "jellyfin_web_url_missing"
    parsed = _parse_http_url(raw, origin_only=False)
    if parsed is None:
        return None, "invalid", "jellyfin_web_url_invalid"
    _scheme, host, _port, bracketed = parsed
    if not _is_valid_private_host(host, bracketed=bracketed):
        return None, "invalid", "jellyfin_web_url_invalid"
    return raw, "configured", None


def parse_jellyfin_api_key(
    raw: str | None,
) -> tuple[str | None, CredentialState, str | None]:
    """Validate presence and safe header characters for the Jellyfin API key."""
    if raw is None or raw == "":
        return None, "missing", "jellyfin_api_key_missing"
    if (
        len(raw) > MAX_API_KEY_CHARS
        or not raw.strip()
        or _has_control_chars(raw)
        or '"' in raw
        or raw != raw.strip()
    ):
        return None, "invalid", "jellyfin_api_key_invalid"
    return raw, "configured", None


def load_config(environ: Mapping[str, str] | None = None) -> MediaConfig:
    """Parse all media configuration variables without touching the filesystem."""
    env = os.environ if environ is None else environ

    root_issues: list[str] = []
    capacity_issues: list[str] = []
    jellyfin_issues: list[str] = []

    root, root_err = parse_media_root(env.get(ENV_MEDIA_ROOT))
    if root_err is not None:
        root_issues.append(root_err)

    volume_uuid, uuid_err = parse_volume_uuid(env.get(ENV_MEDIA_VOLUME_UUID))
    if uuid_err is not None:
        root_issues.append(uuid_err)

    reserve_bytes, reserve_err = parse_bounded_int(
        env.get(ENV_MEDIA_RESERVE_BYTES),
        default=DEFAULT_RESERVE_BYTES,
        minimum=1,
        maximum=MAX_INT64,
        error_code="reserve_bytes_invalid",
    )
    if reserve_err is not None:
        capacity_issues.append(reserve_err)

    warning_bytes, warning_err = parse_bounded_int(
        env.get(ENV_MEDIA_WARNING_BYTES),
        default=DEFAULT_WARNING_BYTES,
        minimum=0,
        maximum=MAX_INT64,
        error_code="warning_bytes_invalid",
    )
    if warning_err is not None:
        capacity_issues.append(warning_err)

    stable_seconds, stable_err = parse_bounded_int(
        env.get(ENV_MEDIA_STABLE_SECONDS),
        default=DEFAULT_STABLE_SECONDS,
        minimum=MIN_STABLE_SECONDS,
        maximum=MAX_STABLE_SECONDS,
        error_code="stable_seconds_invalid",
    )
    if stable_err is not None:
        capacity_issues.append(stable_err)

    api_origin, origin_err = parse_jellyfin_api_origin(env.get(ENV_JELLYFIN_API_ORIGIN))
    if origin_err is not None:
        jellyfin_issues.append(origin_err)

    web_url, web_url_state, web_url_err = parse_jellyfin_web_url(
        env.get(ENV_JELLYFIN_WEB_URL)
    )
    if web_url_err is not None:
        jellyfin_issues.append(web_url_err)

    api_key, api_key_state, api_key_err = parse_jellyfin_api_key(
        env.get(ENV_JELLYFIN_API_KEY)
    )
    if api_key_err is not None:
        jellyfin_issues.append(api_key_err)

    return MediaConfig(
        root=root,
        volume_uuid=volume_uuid,
        reserve_bytes=reserve_bytes,
        warning_bytes=warning_bytes,
        stable_seconds=stable_seconds,
        jellyfin_api_origin=api_origin,
        jellyfin_web_url=web_url,
        jellyfin_web_url_state=web_url_state,
        jellyfin_api_key=api_key,
        jellyfin_api_key_state=api_key_state,
        root_issues=tuple(root_issues),
        capacity_issues=tuple(capacity_issues),
        jellyfin_issues=tuple(jellyfin_issues),
    )


def evaluate_capacity(
    free_bytes: int | None,
    reserve_bytes: int | None,
    warning_bytes: int | None,
) -> CapacityAssessment:
    """Evaluate free bytes against reserve and warning thresholds without overflow."""
    if (
        free_bytes is None
        or reserve_bytes is None
        or warning_bytes is None
        or free_bytes < 0
    ):
        return CapacityAssessment(
            state="unknown",
            free_bytes=free_bytes
            if free_bytes is not None and free_bytes >= 0
            else None,
            reserve_bytes=reserve_bytes,
            warning_bytes=warning_bytes,
            headroom_bytes=None,
            reason="capacity_unknown",
        )
    if free_bytes < reserve_bytes:
        return CapacityAssessment(
            state="blocked",
            free_bytes=free_bytes,
            reserve_bytes=reserve_bytes,
            warning_bytes=warning_bytes,
            headroom_bytes=0,
            reason="below_reserve",
        )
    # Overflow-safe comparison: free < reserve + warning <=> (free - reserve) < warning.
    headroom = free_bytes - reserve_bytes
    if headroom < warning_bytes:
        return CapacityAssessment(
            state="warning",
            free_bytes=free_bytes,
            reserve_bytes=reserve_bytes,
            warning_bytes=warning_bytes,
            headroom_bytes=headroom,
            reason="below_warning",
        )
    return CapacityAssessment(
        state="ready",
        free_bytes=free_bytes,
        reserve_bytes=reserve_bytes,
        warning_bytes=warning_bytes,
        headroom_bytes=headroom,
        reason=None,
    )
