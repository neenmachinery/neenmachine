"""Inbound iMessage media (NM-257 S4): download, store, describe, prune.

`save` downloads a message's media parts from Linq's CDN into
`$NM_DATA_DIR/agent/inbox/<event-digest>/<n>.<ext>` (directories 0700, files 0600)
and returns one host-written line per part for the event text. The agent opens the
files with its normal file tools. The inbox is not in artifacts, not in the SQLite
backup (it copies only `<service>.db`), and not in git. `prune` deletes message
directories older than KEEP.

Linq docs (attachments guide, "Domain Allowlisting"; OpenAPI `MediaPartResponse`):
a received media part is `{"type": "media", "id", "url", "filename", "mime_type",
"size_bytes"}`, its `url` is a presigned HTTPS URL on `cdn.linqapp.com`, and
HEIC/HEIF/TIFF images arrive as `image/jpeg` and CAF voice memos as `audio/mp4`.

Safety: only https on CDN_HOST (port 443, no user info), also after each redirect;
no other host is ever contacted. Each download has one whole-request deadline, and
the size caps are enforced while reading. A finished file is written as `.part`
and renamed, so a crash never leaves a partial file under its final name, and a
finished file is reused instead of downloaded again. Logs and lines carry no URL
and no sender filename; logs carry counts, sizes, and allowlisted types only.
"""

import logging
import os
import re
import shutil
import ssl
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from nm_core.config import data_dir

from .transcribe import Transcript

CDN_HOST = "cdn.linqapp.com"
FILE_CAP = 25 * 1024 * 1024
MESSAGE_CAP = 50 * 1024 * 1024
MAX_FILES = 10  # media parts saved per message; the rest get one line
DEADLINE_SECONDS = 120  # one whole download, redirects included
MESSAGE_DEADLINE_SECONDS = 240  # every download of one message
TRANSCRIBE_DEADLINE_SECONDS = 600  # later voice notes of one message start by then
TIMEOUT_SECONDS = 20  # one socket operation
MAX_REDIRECTS = 3
READ_SIZE = 64 * 1024
KEEP = timedelta(days=30)
# Allowlisted types and their file extension. Linq converts HEIC, HEIF, and TIFF
# to JPEG and CAF voice memos to M4A (`audio/mp4`) before they reach us.
TYPES = {
    "image/jpeg": "jpeg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "application/pdf": "pdf",
    "text/plain": "txt",
    "text/csv": "csv",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
}
_DIGEST = re.compile(r"[0-9a-f]{32}")
_REDIRECTS = (301, 302, 303, 307, 308)
_LOG = logging.getLogger("nm_core.agent.inbox")


@dataclass(frozen=True, repr=False)
class Media:
    """One media part. `mime_type` is set only for an allowlisted type."""

    url: str | None
    mime_type: str | None
    size_bytes: int | None

    def __repr__(self):
        return f"Media(type={self.mime_type})"


def media(part: dict) -> Media:
    """Read a `media` part leniently: a bad field makes it unsupported or unsaved."""
    url = part.get("url")
    mime = part.get("mime_type")
    mime = mime.split(";")[0].strip().lower() if isinstance(mime, str) else None
    size = part.get("size_bytes")
    return Media(
        url if isinstance(url, str) else None,
        mime if mime in TYPES else None,
        size if isinstance(size, int) and not isinstance(size, bool) else None,
    )


def root() -> Path:
    return data_dir() / "agent" / "inbox"


class _Failed(Exception):
    """A download that saved nothing. The reason is a fixed code, never a URL."""


class CdnResponse:
    """One HTTPS response; every read waits at most the time left."""

    def __init__(self, target: str, left: Callable[[], float]):
        self._left = left
        self._connection = HTTPSConnection(
            CDN_HOST, 443, timeout=TIMEOUT_SECONDS, context=ssl.create_default_context()
        )
        try:
            self._connection.connect()
            self._sock = self._connection.sock
            self._sock.settimeout(left())
            self._connection.request(
                "GET", target, headers={"User-Agent": "neenmachine"}
            )
            self._sock.settimeout(left())
            self._response = self._connection.getresponse()
        except BaseException:
            self._connection.close()
            raise
        self.status = self._response.status

    def header(self, name: str) -> str | None:
        return self._response.getheader(name)

    def read(self, size: int) -> bytes:
        self._sock.settimeout(self._left())
        return self._response.read1(size)

    def close(self) -> None:
        self._connection.close()


def _target(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != CDN_HOST
        or parts.port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
    ):
        raise _Failed("host")
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


def _download(url, path: Path, cap: int, opener, clock, limit: float) -> int:
    deadline = min(clock() + DEADLINE_SECONDS, limit)

    def left():
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError("download deadline")
        return min(TIMEOUT_SECONDS, remaining)

    for _ in range(MAX_REDIRECTS + 1):
        response = opener(_target(url), left)
        try:
            if response.status in _REDIRECTS:
                url = urljoin(url, response.header("location") or "")
                continue
            if response.status != 200:
                raise _Failed("status")
            length = response.header("content-length") or ""
            if length.isdigit() and int(length) > cap:
                raise _Failed("too_large")
            return _write(
                response, path, cap, int(length) if length.isdigit() else None
            )
        finally:
            response.close()
    raise _Failed("redirects")


def _write(response, path: Path, cap: int, length: int | None) -> int:
    partial = path.with_name(path.name + ".part")
    fd = os.open(partial, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    written = 0
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), 0o600)
            while piece := response.read(min(READ_SIZE, cap + 1 - written)):
                written += len(piece)
                if written > cap:
                    raise _Failed("too_large")
                out.write(piece)
        # A peer that closes early ends the read with b"" and no error.
        if length is not None and written != length:
            raise _Failed("truncated")
        os.replace(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return written


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{max(1, -(-n // 1024))} KB"


def _save_one(item: Media, n: int, directory: Path, budget: int, opener, clock, limit):
    """Save one part; return its event line, outcome, and size (None if not saved).

    A saved voice note's line is replaced by `_voice_line` after every download."""
    if item.mime_type is None:
        return f"[attachment {n}: unsupported type, not saved]", "unsupported", None
    voice = " voice note" if item.mime_type.startswith("audio/") else ""
    cap = min(FILE_CAP, budget)
    try:
        directory.parent.parent.mkdir(parents=True, exist_ok=True)
        _private_dir(directory.parent)
        _private_dir(directory)
        path = directory / f"{n}.{TYPES[item.mime_type]}"
        if path.is_file() and not path.is_symlink():
            size, outcome = path.stat().st_size, "reused"  # saved in an earlier pass
        else:
            if item.url is None:
                raise _Failed("no_url")
            # size_bytes is only an upper-bound precheck: Linq may convert the file.
            if cap <= 0 or (item.size_bytes or 0) > cap:
                raise _Failed("too_large")
            size, outcome = (
                _download(item.url, path, cap, opener, clock, limit),
                "saved",
            )
    except (_Failed, OSError, HTTPException, ValueError) as exc:
        reason = str(exc) if isinstance(exc, _Failed) else type(exc).__name__
        _LOG.warning("inbox media failed type=%s reason=%s", item.mime_type, reason)
        return (
            f"[attachment {n}: {item.mime_type}{voice}, could not be saved]",
            "failed",
            None,
        )
    return (
        f"[attachment {n}: {item.mime_type}, {_size(size)}, path {path}]",
        outcome,
        size,
    )


def _clock_time(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _voice_line(n, mime, size, path, transcript: Transcript | None) -> str:
    head = f"[voice note {n}: "
    if transcript is None:
        return f"{head}{mime}, {_size(size)}, path {path}, transcript unavailable]"
    heard = "transcript"
    if transcript.heard + 1 < transcript.seconds:
        heard = f"transcript of the first {_clock_time(transcript.heard)}"
    text = transcript.text or "(no speech heard)"
    return (
        f"{head}{_clock_time(transcript.seconds)}, {_size(size)}, path {path}, "
        f"{heard}: {text}]"
    )


def save(
    items: Sequence[Media],
    digest: str,
    *,
    inbox: Path | None = None,
    opener: Callable = CdnResponse,
    clock: Callable[[], float] = time.monotonic,
    transcribe: Callable[[Path], Transcript | None] = lambda path: None,
) -> list[str]:
    """Save a message's media and return one event line per part.

    Never raises for one part: a failed or refused part gets a line saying it could
    not be saved, so the message's text and later parts are kept. Saved voice notes
    are transcribed after every download, so a slow transcription never shortens
    a later download's deadline; a failed one still keeps the saved path."""
    if not _DIGEST.fullmatch(digest):
        raise ValueError("digest")
    inbox = root() if inbox is None else inbox
    lines, used, outcomes, sizes, voices = [], 0, [], [], []
    limit = clock() + MESSAGE_DEADLINE_SECONDS
    directory = inbox / digest
    for n, item in enumerate(items[:MAX_FILES], 1):
        line, outcome, size = _save_one(
            item, n, directory, MESSAGE_CAP - used, opener, clock, limit
        )
        lines.append(line)
        outcomes.append(outcome)
        if size is not None:
            used += size
            sizes.append(size)
            if item.mime_type.startswith("audio/"):
                voices.append((n, item.mime_type, size))
    limit = clock() + TRANSCRIBE_DEADLINE_SECONDS
    for n, mime, size in voices:
        path = directory / f"{n}.{TYPES[mime]}"
        transcript = transcribe(path) if clock() < limit else None
        lines[n - 1] = _voice_line(n, mime, size, path, transcript)
    if len(items) > MAX_FILES:
        lines.append(f"[{len(items) - MAX_FILES} more attachments not saved]")
    _LOG.info(
        "inbox media parts=%s saved=%s reused=%s failed=%s unsupported=%s bytes=%s",
        len(items),
        outcomes.count("saved"),
        outcomes.count("reused"),
        outcomes.count("failed"),
        outcomes.count("unsupported"),
        sum(sizes),
    )
    return lines


def prune(now: datetime, *, inbox: Path | None = None) -> int:
    """Delete message directories last changed more than KEEP before `now`."""
    inbox = root() if inbox is None else inbox
    cutoff = (now - KEEP).timestamp()
    removed = failed = 0
    try:
        entries = list(os.scandir(inbox))
    except FileNotFoundError:
        return 0
    except OSError as exc:
        _LOG.warning("inbox prune failed reason=%s", type(exc).__name__)
        return 0
    for entry in entries:
        if not _DIGEST.fullmatch(entry.name) or not entry.is_dir(follow_symlinks=False):
            continue
        try:
            if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                shutil.rmtree(entry.path)
                removed += 1
        except OSError as exc:  # logged here so poll is never backed off by prune
            failed += 1
            _LOG.warning("inbox prune failed reason=%s", type(exc).__name__)
    if removed or failed:
        _LOG.info("inbox pruned directories=%s failed=%s", removed, failed)
    return removed
