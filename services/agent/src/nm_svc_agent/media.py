"""`reply.attach`: the one nm_write action this process answers itself.

It turns a file into an artifact bound to the active main-thread event. The
event's turn projection places it in the transcript, and for a texted event in
the outbox, after the replies that came before the call (`main_thread`).

A `path` must be a regular file under the agent's data directory (its zeta
workspace is inside it), at most MAX_BYTES, of one TYPES extension whose bytes
match it, and must not look like a secret. Nothing here logs a path or a name.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Annotated
from urllib.parse import quote
from uuid import uuid4

from nm_core.agent import workspace_path
from nm_core.config import data_dir
from nm_core.manifest import LOOPBACK, discover
from nm_core.web import REPO_ROOT
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .registry import RegistryError

ATTACH = "reply.attach"
DESCRIPTION = (
    "Attach an image or file to the reply of the event being answered now, after "
    "the replies already written. Give exactly one of artifact_id or path. A path is "
    "a file under the agent workspace or data directory, at most 25 MB: JPEG, PNG, "
    "GIF, HEIC, WebP, PDF, CSV, plain text, vCard, or iCalendar."
)
MAX_BYTES = 25 * 1024 * 1024
TIMEOUT_SECONDS = 30  # one loopback artifacts request, up to MAX_BYTES
# Extension -> the MIME type sent with the file. The extension decides; the
# bytes of a path must match it (`_matches`).
TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".vcf": "text/vcard",
    ".ics": "text/calendar",
}
_SECRET_PARTS = frozenset({"accounts", "secrets", ".ssh", ".gnupg", "keychains"})
_SECRET_WORDS = re.compile(
    r"^\.env|secret|credential|passw|token|api[-_]?key|private[-_]?key|^id_(rsa|ed25519|ecdsa)",
    re.IGNORECASE,
)
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")

Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")]


class AttachParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    artifact_id: Id | None = None
    path: Annotated[str, Field(min_length=1, max_length=4096)] | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.artifact_id is None) == (self.path is None):
            raise ValueError("Give exactly one of artifact_id or path.")
        return self


SCHEMA = {
    "type": "object",
    "properties": {
        "artifact_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,100}$"},
        "path": {"type": "string", "minLength": 1, "maxLength": 4096},
    },
    "required": [],
    "additionalProperties": False,
    "description": "Exactly one of artifact_id or path.",
}


@dataclass(frozen=True)
class Attach:
    """A validated reply.attach, the counterpart of `registry.ValidatedWrite`."""

    params: AttachParams
    name: str = ATTACH
    read_after: str = "artifacts.list"
    # The audit summary: fixed text, never the path or the file.
    summary: str = f"Attach a file to the reply ({ATTACH})"


def prepare(params) -> Attach:
    try:
        return Attach(AttachParams.model_validate(params))
    except ValidationError as exc:
        issues = [
            {
                "path": ("params" + "".join(f".{p}" for p in item["loc"]))[:96],
                "message": item["msg"][:160],
            }
            for item in exc.errors(
                include_url=False, include_context=False, include_input=False
            )[:8]
        ]
        raise RegistryError("invalid_params", ATTACH, issues) from None


class Refused(Exception):
    """A refused attach; `code` is the tool error code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def roots(data=None) -> tuple[Path, ...]:
    data = data or data_dir()
    return (workspace_path(data), data / "agent")


def outbound_name(name: str) -> str:
    """A safe file name for Linq from an artifact name: no path, no odd bytes."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    stem = _UNSAFE.sub("_", stem).strip("._-")[:80] or "attachment"
    ext = _UNSAFE.sub("", ext)[:10].lower()
    return f"{stem}.{ext}" if ext else stem


def mime_of(name: str) -> str | None:
    return TYPES.get(Path(name).suffix.lower())


def _secret(path: Path) -> bool:
    return any(
        part.lower() in _SECRET_PARTS or _SECRET_WORDS.search(part)
        for part in path.parts
    )


def _matches(mime: str, data: bytes) -> bool:
    head = data[:32]
    if mime == "image/jpeg":
        return head.startswith(b"\xff\xd8\xff")
    if mime == "image/png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if mime == "image/webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if mime == "image/heic":
        return head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1")
    if mime == "application/pdf":
        return head.startswith(b"%PDF-")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return "\x00" not in text


def read_path(raw: str, allowed: tuple[Path, ...]) -> tuple[str, str, bytes]:
    """(name, mime, bytes) of an attachable file, else Refused."""
    given = Path(raw)
    if not given.is_absolute():
        given = allowed[0] / given
    if _secret(given):
        raise Refused("path_refused")
    try:
        resolved = given.resolve(strict=True)
    except OSError, RuntimeError:
        raise Refused("not_found") from None
    # resolve() follows every link: a link that leaves the roots is refused here.
    if _secret(resolved) or not any(
        resolved.is_relative_to(root.resolve()) for root in allowed
    ):
        raise Refused("path_refused")
    mime = mime_of(resolved.name)
    if mime is None:
        raise Refused("unsupported_type")
    try:
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Refused("path_refused") from None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Refused("path_refused")
        if info.st_size > MAX_BYTES:
            raise Refused("too_large")
        data = file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise Refused("too_large")
    if not data or not _matches(mime, data):
        raise Refused("unsupported_type")
    return resolved.name, mime, data


def checked(artifact: dict) -> dict:
    """The fields kept of an artifact, or Refused when it cannot be attached."""
    if not isinstance(artifact, dict):
        raise TypeError("artifact JSON")
    id, name, size = (artifact.get(k) for k in ("id", "name", "size"))
    if not isinstance(id, str) or not isinstance(name, str) or type(size) is not int:
        raise ValueError("artifact JSON")
    mime = mime_of(name)
    if mime is None:
        raise Refused("unsupported_type")
    if not 0 < size <= MAX_BYTES:
        raise Refused("too_large")
    return {"artifact_id": id, "name": name, "mime": mime, "size": size}


# loopback artifacts API


def _artifacts():
    return next(m for m in discover(REPO_ROOT) if m.name == "artifacts")


def _call(method, path, body=None, headers=None, limit=1 << 20):
    manifest = _artifacts()
    conn = HTTPConnection(LOOPBACK, manifest.port, timeout=TIMEOUT_SECONDS)
    try:
        conn.request(method, f"{manifest.route}/api{path}", body, headers or {})
        with conn.getresponse() as response:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError("artifact response too large")
            return response.status, data
    finally:
        conn.close()


def upload(name: str, mime: str, data: bytes) -> dict:
    """Store the bytes as a new artifact; return its JSON."""
    boundary = uuid4().hex
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="upload"\r\nContent-Type: {mime}\r\n\r\n'
    ).encode()
    named = (
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="name"\r\n\r\n'
    ).encode() + name.encode()
    body = head + data + named + f"\r\n--{boundary}--\r\n".encode()
    status, raw = _call(
        "POST",
        "/files",
        body,
        {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Neenmachine-Author": "agent",
        },
    )
    if status != 201:
        raise Refused("upload_failed")
    return json.loads(raw)


def artifact(artifact_id: str) -> dict:
    status, raw = _call("GET", f"/files/{quote(artifact_id, safe='')}")
    if status == 404:
        raise Refused("not_found")
    if status != 200:
        raise Refused("upload_failed")
    return json.loads(raw)


def content(artifact_id: str) -> bytes | None:
    """An artifact's bytes, or None when it is gone (trashed or deleted)."""
    status, raw = _call(
        "GET", f"/files/{quote(artifact_id, safe='')}/raw", limit=MAX_BYTES
    )
    if status == 404:
        return None
    if status != 200:
        raise OSError("artifacts unavailable")
    return raw


def store(params: AttachParams) -> dict:
    """Blocking: the artifact fields of the attach (uploading a path first)."""
    try:
        if params.path is not None:
            name, mime, data = read_path(params.path, roots())
            return checked(upload(name, mime, data))
        return checked(artifact(params.artifact_id))
    except OSError, HTTPException, ValueError, TypeError:
        raise Refused("outcome_unknown") from None
