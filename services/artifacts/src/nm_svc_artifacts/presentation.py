"""Treat uploaded names and media type hints as untrusted display data."""

import re
import unicodedata
from mimetypes import MimeTypes
from os.path import splitext
from urllib.parse import quote

_TYPES = MimeTypes()
for _ext, _mime in {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".webp": "image/webp",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".xhtml": "application/xhtml+xml",
    ".svg": "image/svg+xml",
}.items():
    _TYPES.add_type(_mime, _ext)

_PLAIN_MIME = re.compile(
    r"[a-z0-9!#$%&'*+.^_`|~\-]+/[a-z0-9!#$%&'*+.^_`|~\-]+", re.ASCII
)
_INLINE = {
    "application/json",
    "application/pdf",
    "audio/aac",
    "audio/flac",
    "audio/mp4",
    "audio/mpeg",
    "audio/ogg",
    "audio/opus",
    "audio/vnd.wave",
    "audio/wav",
    "audio/webm",
    "audio/x-wav",
    "image/avif",
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/vnd.microsoft.icon",
    "image/webp",
    "image/x-icon",
    "text/csv",
    "text/markdown",
    "text/plain",
    "video/mp4",
    "video/mpeg",
    "video/ogg",
    "video/quicktime",
    "video/webm",
}


_SLASHES = str.maketrans(dict.fromkeys("\\／∕⁄⧸＼﹨∖⧵", "/"))


def sanitize_name(name: str) -> str:
    name = name.translate(_SLASHES).rsplit("/", 1)[-1]
    name = "".join(
        char for char in name if unicodedata.category(char) not in ("Cc", "Cf")
    )
    name = name.strip()
    if len(name.encode("utf-8")) > 255:
        stem, ext = splitext(name)
        ext_bytes = len(ext.encode("utf-8"))
        if ext_bytes > 16:
            stem, ext, ext_bytes = name, "", 0
        name = (
            stem.encode("utf-8")[: 255 - ext_bytes].decode("utf-8", "ignore").rstrip()
            + ext
        )
    return name if name and name not in (".", "..") else "artifact"


def mime_type(name: str, hint: str) -> str:
    mime, _ = _TYPES.guess_type(name)
    return mime or (
        hint.lower()
        if _PLAIN_MIME.fullmatch(hint.lower())
        else "application/octet-stream"
    )


def _active_text(mime: str) -> bool:
    return mime != "image/svg+xml" and (
        mime.endswith(("/xml", "+xml"))
        or mime
        in {
            "text/html",
            "application/xhtml+xml",
            "text/javascript",
            "application/javascript",
            "application/x-javascript",
            "text/ecmascript",
            "application/ecmascript",
            "text/jscript",
            "text/livescript",
            "text/x-javascript",
            "text/x-ecmascript",
            "application/x-ecmascript",
        }
        or re.fullmatch(r"text/javascript1\.[0-5]", mime) is not None
    )


# Text files that browsers and uploaders often label with a generic or
# non-text type. Only the preview kind changes; the raw response keeps the
# stored type.
_TEXT_SUFFIXES = (
    ".log",
    ".txt",
    ".text",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".env",
    ".example",
    ".sh",
    ".bash",
    ".zsh",
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".css",
    ".sql",
    ".go",
    ".rs",
    ".rb",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".swift",
    ".kt",
    ".lua",
    ".diff",
    ".patch",
    ".xml",
    ".tex",
)


def is_html(name: str) -> bool:
    return name.lower().endswith((".html", ".htm"))


def kind(mime: str, name: str) -> str:
    if is_html(name):
        return "html"
    found = _kind(mime)
    if found == "other" and name.lower().endswith(_TEXT_SUFFIXES):
        return "text"
    return found


def _kind(mime: str) -> str:
    if _active_text(mime):
        return "text"
    family = mime.split("/", 1)[0]
    if family in ("image", "audio", "video"):
        return family
    return {
        "application/pdf": "pdf",
        "application/json": "json",
        "text/markdown": "markdown",
        "text/csv": "csv",
    }.get(mime, "text" if family == "text" else "other")


def file_headers(mime: str, name: str, download: bool) -> dict[str, str]:
    disposition = "attachment" if download or mime not in _INLINE else "inline"
    return {
        "Content-Type": "text/plain; charset=utf-8" if _active_text(mime) else mime,
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}",
    }
