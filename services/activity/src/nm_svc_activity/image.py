"""Stream auth-gated images that appear in one activity event's detail.

Not an open proxy: the URL must appear in the event's body or comments, the host must
belong to the event's source, and credentials only go to that source's image host.
"""

import html
import re
from collections.abc import Iterator
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urljoin, urlsplit

from nm_core.github import GitHub, GitHubError

from . import detail, linear
from .model import NotConfigured

MAX_BYTES = 20 * 1024 * 1024
# Raster types only: SVG can carry script, and an <img> never needs it from these hosts.
TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"})
_GITHUB_ASSET = re.compile(
    r"/user-attachments/assets/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
)
_SIGNED_HOST = "private-user-images.githubusercontent.com"
_LINEAR_HOST = "uploads.linear.app"
_SIGNED = re.compile(r"https://private-user-images\.githubusercontent\.com/[^\"'\s<>]+")
_URL = re.compile(r"https://[^\s\"'<>()\[\]\\]+")
# GitHub's signed URLs expire after about five minutes.
_SIGNED_SECONDS = 240
_signed: dict[int, tuple[float, dict[str, str]]] = {}
_signed_lock = Lock()
_CHUNK = 64 * 1024


class ImageError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _host(url: str) -> str | None:
    """The allowlisted host of a plain https URL, or None."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or port:
        return None
    host = parts.netloc
    if host == "github.com" and _GITHUB_ASSET.fullmatch(parts.path) and not parts.query:
        return host
    return host if host in (_SIGNED_HOST, _LINEAR_HOST) else None


def _urls(found: dict) -> set[str]:
    texts = [found.get("body"), found.get("description")]
    comments = found.get("comments", []) or (found.get("conversation") or {}).get(
        "items", []
    )
    texts += [comment.get("body") for comment in comments]
    return {
        url.rstrip(".,;:!?*_~")
        for text in texts
        if isinstance(text, str)
        for url in _URL.findall(text)
    }


def _signed_urls(event: dict, repo_root: Path) -> dict[str, str]:
    """Map attachment ids in the item's body to GitHub's short-lived signed URLs."""
    now = monotonic()
    with _signed_lock:
        expires, mapping = _signed.get(event["id"], (0, {}))
    if expires > now:
        return mapping
    segments = detail.body_item(event)
    if segments is None:
        return {}
    item = GitHub(repo_root).repo_json(
        event["scope"], *segments, accept="application/vnd.github.full+json"
    )
    body_html = item.get("body_html") if isinstance(item, dict) else None
    mapping = {}
    for url in _SIGNED.findall(body_html if isinstance(body_html, str) else ""):
        url = html.unescape(url)
        name = urlsplit(url).path.rsplit("/", 1)[-1]
        if m := re.fullmatch(r"[0-9]+-([0-9a-f-]{36})\.[a-z0-9]+", name):
            mapping[m[1]] = url
    with _signed_lock:
        for key in [key for key, (at, _) in _signed.items() if at <= now]:
            del _signed[key]
        _signed[event["id"]] = (now + _SIGNED_SECONDS, mapping)
    return mapping


def _request(url: str, headers: dict[str, str]):
    parts = urlsplit(url)
    conn = HTTPSConnection(parts.netloc, timeout=10)
    try:
        conn.request(
            "GET",
            parts.path + (f"?{parts.query}" if parts.query else ""),
            headers=headers,
        )
        return conn, conn.getresponse()
    except OSError, HTTPException:
        conn.close()
        raise ImageError(502, "image request failed") from None


def _open(url: str, headers: dict[str, str]):
    """GET the image, following at most one redirect on the same host."""
    conn, response = _request(url, headers)
    if response.status in (301, 302, 303, 307, 308):
        target = urljoin(url, response.getheader("Location") or "")
        conn.close()
        # Never follow to another host: the credential header would go with it.
        if _host(target) != urlsplit(url).netloc:
            raise ImageError(502, "image redirect refused")
        conn, response = _request(target, headers)
    if response.status != 200:
        conn.close()
        raise ImageError(502, "image request failed")
    return conn, response


def fetch(
    event: dict, url: str, repo_root: Path
) -> tuple[str, int | None, Iterator[bytes]]:
    """Return (content type, length, chunks) for an image in the event's detail."""
    host = _host(url)
    source = event["source"]
    if host is None or source != ("linear" if host == _LINEAR_HOST else "github"):
        raise ImageError(400, "image host is not allowed")
    status, payload = detail.resolve(event, repo_root)
    if status != 200:
        raise ImageError(status, payload["error"])
    if payload["detail"] is None or url not in _urls(payload["detail"]):
        raise ImageError(404, "image is not in this event")

    headers = {"Accept": ", ".join(sorted(TYPES))}
    if host == _LINEAR_HOST:
        workspace = re.match(r"https://linear\.app/([^/#?]+)/", event["url"] or "")
        try:
            if workspace is None:
                raise NotConfigured
            headers["Authorization"] = linear.key(workspace[1])
        except NotConfigured:
            raise ImageError(503, "Linear is not configured") from None
        except RuntimeError:
            raise ImageError(503, "Linear account unavailable") from None
    elif host == "github.com":
        try:
            signed = _signed_urls(event, repo_root).get(
                _GITHUB_ASSET.fullmatch(urlsplit(url).path)[1]
            )
        except GitHubError as exc:
            raise ImageError(
                403 if exc.kind == "allowlist" else 502, "GitHub image lookup failed"
            ) from None
        if signed is None or _host(signed) != _SIGNED_HOST:
            raise ImageError(404, "image is not in this event")
        url = signed

    conn, response = _open(url, headers)
    content_type = (
        (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
    )
    length = response.getheader("Content-Length") or ""
    length = int(length) if length.isascii() and length.isdecimal() else None
    if content_type not in TYPES:
        conn.close()
        raise ImageError(415, "not an image")
    if length is not None and length > MAX_BYTES:
        conn.close()
        raise ImageError(413, "image is too large")

    def chunks():
        sent = 0
        try:
            while sent < MAX_BYTES and (
                chunk := response.read(min(_CHUNK, MAX_BYTES - sent))
            ):
                sent += len(chunk)
                yield chunk
        finally:
            conn.close()

    return content_type, length, chunks()
