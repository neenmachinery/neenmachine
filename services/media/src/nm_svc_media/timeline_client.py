"""Loopback-only HTTP adapter for posting fixed PII-free movie import notices to timeline.

Connects strictly to the local timeline service over `127.0.0.1` using `http.client`
directly so environment proxy variables are never consulted and HTTP 3xx redirects
are never followed. Structurally accepts only the slice-A 32-hex idempotency key so
no movie title, filename, path, provider, volume, or user data can ever be sent.
"""

from __future__ import annotations

import http.client
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from nm_core.manifest import LOOPBACK, Manifest, discover

from .model import validate_hex32_id

TIMELINE_PROFILE = "neenmachine"
TIMELINE_AUTHOR = "media"
TIMELINE_IMPORT_BODY = "Added a movie to the library."
DEFAULT_TIMELINE_TIMEOUT_SECONDS = 5.0
_MAX_TIMELINE_RESPONSE_BYTES = 64 * 1024

_REPO_ROOT = Path(__file__).resolve().parents[4]

ManifestLoader = Callable[[], Manifest | None]


@dataclass(frozen=True, slots=True)
class TimelinePostResult:
    """Bounded loopback timeline post outcome without payloads, paths, or secrets."""

    ok: bool
    replayed: bool = False
    reason: str | None = None


def _discover_timeline_manifest() -> Manifest | None:
    manifests = {item.name: item for item in discover(_REPO_ROOT)}
    return manifests.get("timeline")


def _classify_http_status(status: int) -> str | None:
    if status in (200, 201):
        return None
    if 300 <= status < 400:
        return "timeline_redirect_rejected"
    if status in (401, 403):
        return "timeline_auth_failed"
    if status == 404:
        return "timeline_not_found"
    if status == 409:
        return "timeline_idempotency_conflict"
    if status == 422:
        return "timeline_rejected"
    return "timeline_http_error"


def _verify_post_receipt(raw_body: bytes, *, expected_id: str) -> str | None:
    if len(raw_body) > _MAX_TIMELINE_RESPONSE_BYTES:
        return "timeline_response_too_large"
    try:
        parsed = json.loads(raw_body.decode("utf-8", errors="strict"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return "timeline_invalid_response"
    if not isinstance(parsed, dict) or parsed.get("id") != expected_id:
        return "timeline_invalid_response"
    return None


class TimelineClient:
    """Loopback-only HTTP client for idempotent fixed-text `POST /timeline/api/posts`."""

    def __init__(
        self,
        *,
        port: int | None = None,
        route: str = "/timeline",
        manifest_loader: ManifestLoader | None = None,
        timeout: float = DEFAULT_TIMELINE_TIMEOUT_SECONDS,
    ) -> None:
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(float(timeout))
            or float(timeout) <= 0.0
        ):
            raise ValueError("timeout must be a positive finite number")
        if port is not None and (type(port) is not int or not (1 <= port <= 65535)):
            raise ValueError("port must be an integer in 1..65535")
        self._port = port
        self._route = route.rstrip("/")
        self._manifest_loader = (
            _discover_timeline_manifest if manifest_loader is None else manifest_loader
        )
        self._timeout = float(timeout)

    def _resolve_target(self) -> tuple[int | None, str | None, str | None]:
        if self._port is not None:
            return self._port, f"{self._route}/api/posts", None
        target = self._manifest_loader()
        if target is None:
            return None, None, "timeline_not_configured"
        if target.host != LOOPBACK:
            return None, None, "timeline_invalid_host"
        return target.port, f"{target.route}/api/posts", None

    def post_movie_imported(self, *, idempotency_key: str) -> TimelinePostResult:
        """Post one fixed PII-free line to profile `neenmachine` with slice-A idempotency."""
        clean_key = validate_hex32_id(idempotency_key)
        port, path, target_err = self._resolve_target()
        if port is None or path is None:
            return TimelinePostResult(
                ok=False, reason=target_err or "timeline_not_configured"
            )

        body = json.dumps(
            {
                "profile": TIMELINE_PROFILE,
                "body": TIMELINE_IMPORT_BODY,
                "idempotency_key": clean_key,
            },
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

        connection = http.client.HTTPConnection(LOOPBACK, port, timeout=self._timeout)
        try:
            connection.request(
                "POST",
                path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "X-Neenmachine-Author": TIMELINE_AUTHOR,
                },
            )
            response = connection.getresponse()
            raw_body = response.read(_MAX_TIMELINE_RESPONSE_BYTES + 1)
            status = response.status
        except TimeoutError:
            return TimelinePostResult(ok=False, reason="timeline_timeout")
        except OSError, http.client.HTTPException:
            return TimelinePostResult(ok=False, reason="timeline_unreachable")
        finally:
            connection.close()

        status_err = _classify_http_status(status)
        if status_err is not None:
            return TimelinePostResult(ok=False, reason=status_err)

        receipt_err = _verify_post_receipt(raw_body, expected_id=clean_key)
        if receipt_err is not None:
            return TimelinePostResult(ok=False, reason=receipt_err)

        return TimelinePostResult(ok=True, replayed=(status == 200), reason=None)
