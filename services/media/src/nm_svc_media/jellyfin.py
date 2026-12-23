"""Loopback-only Jellyfin reachability adapter.

Connects strictly to the validated lexical loopback `NM_JELLYFIN_API_ORIGIN` using
`http.client` directly so environment proxy variables are never consulted and
HTTP 3xx redirects are never followed. Never logs or returns tokens, origins,
or response bodies.
"""

from __future__ import annotations

import http.client
from dataclasses import dataclass

from .config import JellyfinApiOrigin, MediaConfig
from .model import JellyfinReachability

DEFAULT_PROBE_TIMEOUT_SECONDS = 2.0
_MAX_RESPONSE_BYTES = 64 * 1024
_PROBE_PATH = "/System/Info"


@dataclass(frozen=True, slots=True)
class JellyfinProbeResult:
    """Bounded reachability result with no origin URL, token, or response payload."""

    state: JellyfinReachability
    reason: str | None = None


def _open_connection(
    origin: JellyfinApiOrigin, *, timeout: float
) -> http.client.HTTPConnection:
    if origin.scheme == "https":
        return http.client.HTTPSConnection(origin.host, origin.port, timeout=timeout)
    return http.client.HTTPConnection(origin.host, origin.port, timeout=timeout)


class JellyfinClient:
    """Bounded server-to-server reachability client for loopback Jellyfin."""

    def __init__(self, *, timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout

    def probe(self, config: MediaConfig) -> JellyfinProbeResult:
        """Check authenticated loopback Jellyfin reachability without redirects or proxies."""
        if config.jellyfin_api_origin is None:
            return JellyfinProbeResult(
                state="misconfigured", reason="jellyfin_api_origin_invalid"
            )
        if config.jellyfin_api_key_state == "missing":
            return JellyfinProbeResult(
                state="unconfigured", reason="jellyfin_api_key_missing"
            )
        if (
            config.jellyfin_api_key_state == "invalid"
            or config.jellyfin_api_key is None
        ):
            return JellyfinProbeResult(
                state="misconfigured", reason="jellyfin_api_key_invalid"
            )

        connection = _open_connection(config.jellyfin_api_origin, timeout=self._timeout)
        try:
            connection.request(
                "GET",
                _PROBE_PATH,
                headers={
                    "Authorization": f'MediaBrowser Token="{config.jellyfin_api_key}"',
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            # Drain bounded body bytes without retaining or logging any content.
            response.read(_MAX_RESPONSE_BYTES)
            status = response.status
        except TimeoutError:
            return JellyfinProbeResult(state="unreachable", reason="jellyfin_timeout")
        except OSError, http.client.HTTPException:
            return JellyfinProbeResult(
                state="unreachable", reason="jellyfin_unreachable"
            )
        finally:
            connection.close()

        if status == 200:
            return JellyfinProbeResult(state="reachable", reason=None)
        if status in (401, 403):
            return JellyfinProbeResult(
                state="auth_failed", reason="jellyfin_auth_failed"
            )
        if 300 <= status < 400:
            return JellyfinProbeResult(
                state="unreachable", reason="jellyfin_redirect_rejected"
            )
        return JellyfinProbeResult(state="unreachable", reason="jellyfin_http_error")


def probe_jellyfin(
    config: MediaConfig, *, timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS
) -> JellyfinProbeResult:
    """Convenience entrypoint for probing Jellyfin reachability."""
    return JellyfinClient(timeout=timeout).probe(config)
