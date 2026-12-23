"""Linq iMessage channel for the main thread: text transport (NM-7 S5A-1) and the
poll adapter (S5A-2).

Nothing here reads the environment at import. `IMessageAdapter.run` returns at
once unless NM_AGENT_IMESSAGE_ENABLED is exactly `true` and every secret parses.

The transport only makes outbound HTTPS requests to one fixed Linq host (and the
presigned upload URL Linq returns for an outbound attachment, without the API key),
and no call provisions or changes a number. A verified Linq webhook (`webhook.py`)
only wakes the poll or marks the sender as typing; message content always comes
from the API. It handles text, inbound media saved by `inbox.py`, the agent's
`message` texts and their files (sent by pre-upload) to the one verified direct
chat, iMessage replies both ways (`message` reply_to out; a reply in names its
target), and tapbacks both ways (reply.react out; the sender's tapbacks on our
texts in), for exactly one allowlisted direct sender.

Private values (the API key, the line number, the allowed sender, chat ids, message
ids, and message bodies) never appear in a repr, an exception, a log line, or the
`check` output. Logs carry metadata only; use `sender_digest` to correlate a sender.

`python -m nm_svc_agent.imessage check` and `subscriptions` are GET-only: their
client cannot send. `subscribe PUBLIC_URL` creates the one webhook subscription.
`share-contact-card` shares the line's contact card into the direct chat once.

Fixture assumptions. The Linq docs and the old homelab consumer do not settle these
(`imessage/linq-api-facts.md`, section 10). The tests use them as fixtures; the
slice-6 no-send check must confirm each one before the channel is enabled:

1. `GET /v3/chats/{id}/messages` returns the newest message first (homelab only).
   `check` prints the observed order. The reader does not rely on it for output
   order (it sorts), only for when it stops paging.
2. the default page size and the order of `GET /v3/chats` (the reader always
   sends `limit` and does not depend on the chat order).
3. whether a reconciled (late) message has an ingest or an original `created_at`.
   the reader pages back to `since` (the caller's watermark minus `POLL_OVERLAP`)
   and returns every record with its id, so the adapter dedupes by message id.
4. whether the line is zero-day retention (polled text would be empty). `inbound`
   reports such a message as kind `empty`, and `check` counts them.
5. idempotency key lifetime and scope. keys are unique per outbound reply and
   chunk, so a key is never reused for different text.
6. read rate limits for the list endpoints (none documented).
7. the unit of the 10,000 character text limit: counted here in UTF-16 code units.
8. the message history retention period of the account (bounds recovery).
9. chat, handle, and message ids are UUIDs, and a message carries `chat_id` (docs
   only). a record without them is refused.
10. a send succeeds with a 2xx JSON body that holds `message.id` (docs: 200).
11. `GET /v3/phone_numbers` returns `phone_numbers[].phone_number` (homelab only;
    used only by `check`).
"""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import ssl
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from threading import Event
from typing import Literal
from urllib.parse import quote, urlencode, urlsplit

from nm_core.agent import LINQ_WEBHOOK_PATH
from nm_core.db import connect, transaction

from . import inbox, media, tapback
from .documents_client import DocumentsClient
from .imessage_contract import MAX_RELEASE_MEDIA, MAX_TEXT_UNITS, utf16_units
from .main_thread import (
    STOP_REASONS,
    ChannelEvent,
    Presentation,
    ThreadInvariant,
    _receipt,
)
from .message_tool import ENABLED_ENV
from .transcribe import Transcriber
from .webhook import (
    MESSAGE_FAILED,
    REACTION_EVENT,
    SECRET_ENV,
    WAKE_EVENT,
    Webhooks,
    parse_secret,
)
from .zeta_client import Unavailable

LINQ_HOST = "api.linqapp.com"
API_PREFIX = "/api/partner/v3"
TIMEOUT_SECONDS = 20  # one socket operation
REQUEST_DEADLINE = 60  # one whole request: connect, send, and read
READ_SIZE = 64 * 1024
MAX_BODY_BYTES = 1024 * 1024
RETRIES = 2
MAX_RETRY_AFTER_SECONDS = 30
PAGE_LIMIT = 100
CHAT_PAGES = 10
MESSAGE_PAGES = 5
POLL_OVERLAP = timedelta(minutes=15)
MAX_LINK_CHARS = 2048  # Linq's link part limit
# Hosts Linq's preview fetcher cannot or must not reach: tailnet and local names.
PRIVATE_SUFFIXES = (".ts.net", ".local", ".internal", ".lan", ".localhost", ".arpa")
CHUNK_UNITS = 1800
REPLY_SNIPPET_CHARS = 120  # of the replied-to text quoted in an event
WEBHOOK_VERSION = "2026-02-03"
DELIVERY_STATUSES = frozenset(
    {"pending", "queued", "sent", "delivered", "received", "read", "failed"}
)
TAPBACK_TYPES = frozenset(tapback.TYPES)
SNIPPET_CHARS = 80  # of our text quoted in a tapback event
HINTS = 16  # message ids a reaction webhook asks the next poll to read
COSMETIC_SECONDS = 3  # one read receipt or typing request, whole
UPLOAD_SECONDS = 300  # one attachment PUT, up to 25 MB, whole
SEND_SIZE = 256 * 1024  # a request body goes out in pieces, each within TIMEOUT_SECONDS
# A file that failed this many times (a transient error, each after the chat
# backoff of 30 s doubling to 5 min: about 25 min in all) is dropped, so it
# cannot block the outbox.
MEDIA_ATTEMPTS = 8
UPLOAD_MARGIN = timedelta(minutes=1)  # a presigned URL this close to expiry is renewed
# A send answer can come before Linq delivered the file: keep it this long.
DELETE_AFTER_SEND = timedelta(minutes=10)
# action -> (method, chat path leaf). 2xx with no body (Linq answers 204).
CHAT_ACTIONS = {
    "read": ("POST", "read"),
    "typing": ("POST", "typing"),
    "typing_stop": ("DELETE", "typing"),
    "share_contact_card": ("POST", "share_contact_card"),
}

API_KEY_ENV = "LINQ_API_KEY"
LINE_ENV = "LINQ_FROM_NUMBER"
SENDERS_ENV = "NM_AGENT_IMESSAGE_ALLOWED_SENDERS"

_LOG = logging.getLogger("nm_core.agent.imessage")
_UUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
_E164 = re.compile(r"\+[1-9][0-9]{7,14}")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_API_KEY = re.compile(r"[\x21-\x7e]{1,4096}")
_CURSOR = re.compile(r"[\x21-\x7e]{1,512}")
# A link host as every URL parser reads it: no port, userinfo, or escapes.
_NETLOC = re.compile(r"[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]")
_TRACE = re.compile(r"[0-9a-fA-F]{32}")
_RFC3339 = re.compile(
    r"(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2}:\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:\d{2})"
)
_CARRIER_WORDS = frozenset({"STOP", "UNSUBSCRIBE", "OPTOUT", "CANCEL", "END", "QUIT"})
_CARRIER_OPT_OUT = re.compile(r"opt[ -]?out", re.IGNORECASE)
_CONVERSATIONAL_STOP = frozenset({"stop", "cancel", "nvm stop"})
_PARAGRAPH = re.compile(r"\n[ \t]*\n\s*")
_LINE = re.compile(r"\n\s*")
_SENTENCE = re.compile(r"[.!?][)\]\"'\u2019\u201d]*\s+")
_SPACE = re.compile(r"\s+")
_FENCE = re.compile(r"[ \t]*(?:```|~~~)")
_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s()]+(?:\([^\s()]*\)[^\s()]*)*)\)")
_URL = re.compile(r"https?://\S*?(?=[*_.,;:!?)\]'\"]*(?:\s|\Z))")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)")

Transport = Callable[
    [str, str, bytes | None, Mapping[str, str]], tuple[int, Mapping[str, str], bytes]
]


class ConfigError(Exception):
    """Configuration is missing or invalid. The message names variables, never values."""


class SendDisabled(Exception):
    """A GET-only client was asked to send."""


class LinqError(Exception):
    """A Linq call failed. Carries only metadata: never a body, id, or number."""

    def __init__(
        self, reason, *, status=None, code=None, trace_id=None, retry_after=None
    ):
        self.reason = reason
        self.status = status
        self.code = code
        self.trace_id = trace_id
        self.retry_after = retry_after
        super().__init__(f"linq {reason} status={status} code={code}")


@dataclass(frozen=True, repr=False)
class Config:
    enabled: bool
    api_key: str
    line: str
    sender: str

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Config:
        """Parse the channel settings. `enabled` is true only for the exact value `true`."""
        if environ is None:
            environ = os.environ
        api_key = environ.get(API_KEY_ENV, "")
        if not _API_KEY.fullmatch(api_key):
            raise ConfigError(f"{API_KEY_ENV} is missing or invalid")
        line = normalize_handle(environ.get(LINE_ENV, ""))
        if line is None or not _E164.fullmatch(line):
            raise ConfigError(f"{LINE_ENV} is missing or not a phone number")
        entries = [e for e in environ.get(SENDERS_ENV, "").split(",") if e.strip()]
        if len(entries) != 1:
            raise ConfigError(f"{SENDERS_ENV} must hold exactly one sender")
        sender = normalize_handle(entries[0])
        if sender is None:
            raise ConfigError(f"{SENDERS_ENV} is not a phone number or email")
        if sender == line:
            raise ConfigError(f"{SENDERS_ENV} must not be {LINE_ENV}")
        return cls(environ.get(ENABLED_ENV) == "true", api_key, line, sender)

    @property
    def allowlist(self) -> frozenset[str]:
        return frozenset({self.sender})

    def __repr__(self):
        return f"Config(enabled={self.enabled}, <redacted>)"


@dataclass(frozen=True, repr=False)
class Inbound:
    """A verified message from the allowed sender. `created_at` is UTC."""

    message_id: str
    chat_id: str
    sender: str
    created_at: datetime
    sent_at: datetime | None
    text: str
    kind: Literal["text", "media", "attachment_only", "empty"]
    media: tuple[inbox.Media, ...] = ()
    reply_to: str | None = None  # the Linq message id it replies to

    def __repr__(self):
        return f"Inbound(kind={self.kind}, <redacted>)"


@dataclass(frozen=True, repr=False)
class Messages:
    """One poll read of a chat.

    `records` are raw message records, deduped by id and sorted oldest first (a
    record without a parseable `created_at` sorts first; `inbound` refuses it).
    `complete` is true when the read reached a message at or before `since` or the
    end of the history; false when the page cap stopped it first (a gap is possible).
    `newest_first` is the observed raw order, None when it cannot be told.
    """

    records: tuple[dict, ...]
    complete: bool
    newest_first: bool | None

    def __repr__(self):
        return f"Messages(count={len(self.records)}, complete={self.complete})"


def normalize_handle(value: object) -> str | None:
    """Normalize a phone number to E.164 or an email to lower case; else None.

    Phone rule from the old consumer: keep digits and `+`; ten digits without `+`
    get `+1`, other lengths get `+`.
    """
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if "@" in value:
        return value if len(value) <= 254 and _EMAIL.fullmatch(value) else None
    if re.search(r"[^0-9+()\-. ]", value):
        return None
    kept = "".join(c for c in value if c.isdigit() or c == "+")
    if not kept.startswith("+"):
        kept = ("+1" if len(kept) == 10 else "+") + kept
    return kept if _E164.fullmatch(kept) else None


def parse_time(value: object) -> datetime | None:
    """Parse an RFC 3339 time with any offset and return it in UTC; else None."""
    if not isinstance(value, str):
        return None
    match = _RFC3339.fullmatch(value)
    if match is None:
        return None
    day, clock, fraction, offset = match.groups()
    fraction = f".{fraction[:6]}" if fraction else ""
    offset = "+00:00" if offset in "Zz" else offset
    try:
        parsed = datetime.fromisoformat(f"{day}T{clock}{fraction}{offset}")
    except ValueError:
        return None
    return parsed.astimezone(UTC)


def _handle_of(record) -> tuple[str | None, bool | None]:
    if not isinstance(record, dict):
        return None, None
    is_me = record.get("is_me")
    return normalize_handle(record.get("handle")), is_me if isinstance(
        is_me, bool
    ) else None


def direct_chat(record: object, line: str, allowlist: frozenset[str]) -> str | None:
    """Return the chat id when the record is a direct chat of `line` with the sender.

    Requires `is_group` exactly False, a UUID id, and the active handles to be
    exactly our line plus the one allowed sender. A handle has left when it has a
    `left_at` or a `status` other than `active`.
    """
    if not isinstance(record, dict) or record.get("is_group") is not False:
        return None
    chat_id = record.get("id")
    handles = record.get("handles")
    if not _is_uuid(chat_id) or not isinstance(handles, list) or len(allowlist) != 1:
        return None
    mine, others = set(), set()
    for entry in handles:
        if not isinstance(entry, dict):
            return None
        if entry.get("left_at") is not None or entry.get("status") not in (
            None,
            "active",
        ):
            continue
        handle, is_me = _handle_of(entry)
        if handle is None:
            return None
        if is_me is True or (is_me is None and handle == line):
            mine.add(handle)
        else:
            others.add(handle)
    return chat_id if mine == {line} and others == allowlist else None


def inbound(record: object, chat_id: str, allowlist: frozenset[str]) -> Inbound | None:
    """Return the verified inbound message, or None to refuse the record."""
    if not isinstance(record, dict) or record.get("is_from_me") is not False:
        return None
    message_id = record.get("id")
    if not _is_uuid(message_id) or not _is_uuid(chat_id):
        return None
    if record.get("chat_id") != chat_id:
        return None
    raw = record.get("from_handle")
    if raw is None:
        raw = record.get("from")
    if isinstance(raw, dict):
        sender, is_me = _handle_of(raw)
        if is_me is True:
            return None
    else:
        sender = normalize_handle(raw)
    if sender is None or sender not in allowlist:
        return None
    created_at = parse_time(record.get("created_at"))
    sent_raw = record.get("sent_at")
    sent_at = None if sent_raw is None else parse_time(sent_raw)
    if created_at is None or (sent_raw is not None and sent_at is None):
        return None
    parts = record.get("parts")
    if parts is None:
        parts = []
    if not isinstance(parts, list):
        return None
    texts, media, other = [], [], False
    for part in parts:
        if not isinstance(part, dict) or not isinstance(part.get("type"), str):
            return None
        if part["type"] == "media":
            media.append(inbox.media(part))
        elif part["type"] != "text":
            other = True
        elif isinstance(part.get("value"), str):
            texts.append(part["value"])
        else:
            return None
    text = "\n".join(texts).replace("\r\n", "\n").replace("\r", "\n").strip()
    if text:
        kind = "text"
    elif any(item.mime_type for item in media):
        kind = "media"
    else:
        kind = "attachment_only" if other or media else "empty"
    reply = record.get("reply_to")
    reply = reply.get("message_id") if isinstance(reply, dict) else None
    return Inbound(
        message_id,
        chat_id,
        sender,
        created_at,
        sent_at,
        text,
        kind,
        tuple(media),
        reply if _is_uuid(reply) and reply != message_id else None,
    )


def reply_context(record: object, chat_id: str) -> str | None:
    """The host line for a reply to `record`, a message of this chat; else None.

    It says whose message it was (`is_from_me` exactly True is the line's own)
    and quotes the start of its text, or names a message with no text.
    """
    if not isinstance(record, dict) or record.get("chat_id") != chat_id:
        return None
    mine = record.get("is_from_me")
    parts = record.get("parts")
    if not isinstance(mine, bool) or not isinstance(parts, list) or not parts:
        return None
    texts = [
        part["value"]
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("value"), str)
    ]
    snippet = _SPACE.sub(" ", " ".join(texts)).strip()[:REPLY_SNIPPET_CHARS]
    whose = "your" if mine else "my"
    if not snippet:
        return f"[in reply to {whose} message without text]"
    return f'[in reply to {whose} message: "{snippet}"]'


def classify(text: str) -> Literal["carrier_stop", "conversational_stop", "text"]:
    """Carrier opt-out words (whole message), then the conversational stop words."""
    value = text.strip()
    if value in _CARRIER_WORDS or _CARRIER_OPT_OUT.fullmatch(value):
        return "carrier_stop"
    if value.casefold() in _CONVERSATIONAL_STOP:
        return "conversational_stop"
    return "text"


@dataclass(frozen=True, repr=False)
class Tapback:
    """The allowed sender's tapback on a text our line sent, read from the API.

    `kind` is a built-in type or the custom emoji; `key` is stable for one
    tapback (the message, the part, and the kind), so a webhook-woken read and
    a poll make one event, and a changed tapback makes a new one.
    """

    message_id: str
    sender: str
    kind: str
    snippet: str
    part: int = 0

    @property
    def key(self) -> str:
        return f"{self.message_id}\0{self.part}\0{self.kind}"

    def __repr__(self):
        return f"Tapback(part={self.part}, <redacted>)"

    def text(self) -> str:
        """The event text the host writes for the tapback."""
        return f'[tapback: {self.kind} on your message: "{self.snippet}"]'


def tapbacks(record: object, chat_id: str, allowlist: frozenset[str]) -> list[Tapback]:
    """The allowed sender's tapbacks on a text our line sent; [] to refuse.

    Only `parts[].reactions[]` of a message with `is_from_me` exactly True in
    this chat count, from a handle in the allowlist that is not us. Built-in
    tapbacks and emoji tapbacks count; stickers and image tapbacks do not. A
    removed tapback is simply gone from the record, so removals are ignored.
    """
    if not isinstance(record, dict) or record.get("is_from_me") is not True:
        return []
    message_id = record.get("id")
    if not _is_uuid(message_id) or record.get("chat_id") != chat_id:
        return []
    parts = record.get("parts")
    if not isinstance(parts, list):
        return []
    found = []
    for index, part in enumerate(parts):
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        value, reactions = part.get("value"), part.get("reactions")
        if not isinstance(value, str) or not isinstance(reactions, list):
            continue
        snippet = _SPACE.sub(" ", value).strip()[:SNIPPET_CHARS]
        for reaction in reactions:
            if not isinstance(reaction, dict) or reaction.get("is_me") is not False:
                continue
            sender, is_me = _handle_of(reaction.get("handle"))
            if is_me is True or sender is None or sender not in allowlist:
                continue
            if kind := _tapback_kind(reaction):
                found.append(Tapback(message_id, sender, kind, snippet, index))
    return found


def _tapback_kind(reaction: dict) -> str | None:
    """A built-in tapback type, an emoji tapback's emoji, else None (stickers,
    image tapbacks, anything unknown)."""
    kind, emoji = reaction.get("type"), reaction.get("custom_emoji")
    if kind == "custom" and isinstance(emoji, str) and 0 < len(emoji) <= 16:
        return emoji
    return kind if kind in TAPBACK_TYPES else None


def plain(text: str) -> str:
    """Strip markdown residue from a plain_text reply, deterministically.

    Code-fence lines go; a leading `#` heading marker, and paired `**` and `__`
    bold markers outside a URL, are removed; `[text](url)` becomes `text url`.
    Every other character, URLs included, stays as it is.
    """
    lines = [_HEADING.sub("", line) for line in text.split("\n")]
    lines = [line for line in lines if not _FENCE.match(line)]
    text = _LINK.sub(r"\1 \2", "\n".join(lines))
    urls = [match.span() for match in _URL.finditer(text)]

    def unbold(match):
        start, end = match.span()
        inside = any(a <= start < b or a < end <= b for a, b in urls)
        return match.group(0) if inside else match.group(1) or match.group(2)

    return _BOLD.sub(unbold, text)


def chunks(text: str, size: int = CHUNK_UNITS) -> list[str]:
    """Split a reply deterministically into texts of at most `size` UTF-16 units.

    Nothing is cut off: a long reply is many plain texts, sent in order. Cut at
    a paragraph, then a line, then a sentence, then a word boundary, else hard:
    only a single word longer than `size` is cut, never inside a surrogate pair.
    """
    text = text.strip()
    if size < 2:
        raise ValueError("chunk size too small")
    pieces, start = [], 0
    while start < len(text):
        piece, start = _cut(text, start, size)
        pieces.append(piece)
    return pieces


def _cut(text: str, start: int, budget: int) -> tuple[str, int]:
    """The next piece from `start`, and where the piece after it starts.

    Only `budget + 1` characters are read, so a whole split is linear.
    """
    window = text[start : start + budget + 1]
    if utf16_units(window) <= budget:
        return window, len(text)  # at most `budget` characters: the rest
    units, end = 0, 0
    for end, char in enumerate(window):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > budget:
            break
    # window[end] overflows; a separator there still ends the piece before it.
    window = window[: end + 1]
    for boundary in (_PARAGRAPH, _LINE, _SENTENCE, _SPACE):
        at = max((m.end() for m in boundary.finditer(window, 1)), default=0)
        # A word boundary anywhere beats a cut inside a word or a URL.
        if (at > end // 2 or boundary is _SPACE) and (piece := window[:at].rstrip()):
            return piece, _skip_space(text, start + at)
    return window[:end], _skip_space(text, start + end)


def _skip_space(text: str, at: int) -> int:
    while at < len(text) and text[at].isspace():
        at += 1
    return at


def preview_link(text: str) -> str | None:
    """The URL when a texted part is exactly one public https link, else None.

    Such a part goes as a Linq link part, so iMessage shows a rich preview. Only
    the text decides: no DNS lookup or fetch. A tailnet or local name, an IP
    literal that is not global, a single-label or numeric host, userinfo, a
    port, or a non-ASCII URL stays plain text.
    """
    url = text.strip() if isinstance(text, str) else ""
    if not url.startswith("https://") or not _CURSOR.fullmatch(url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    # `\` and `%` in the authority make fetchers see another host than urlsplit.
    if len(url) > MAX_LINK_CHARS or not _NETLOC.fullmatch(parts.netloc):
        return None
    host = (parts.hostname or "").rstrip(".")
    try:
        return url if ipaddress.ip_address(host).is_global else None
    except ValueError:
        pass
    labels = host.split(".")
    if (
        len(labels) < 2
        or not all(labels)
        or labels[-1].isdigit()
        or f".{host}".endswith(PRIVATE_SUFFIXES)
    ):
        return None
    return url


def idempotency_key(outbound_id: str, index: int) -> str:
    """A stable Linq key for one part of one outbound reply (no raw id inside)."""
    if not isinstance(outbound_id, str) or not outbound_id:
        raise ValueError("outbound id required")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise ValueError("chunk index out of range")
    return f"nm-agent-{hashlib.sha256(outbound_id.encode()).hexdigest()[:40]}-{index}"


# Dormant NM-283 S3 pure multipart request helpers (unreachable from production
# control flow until Slice 4 activation).


def release_idempotency_key(release_id: str) -> str:
    """Stable Linq message idempotency key derived once from a reply release ID."""
    return idempotency_key(release_id, 0)


def build_multipart_message_body(
    text: str,
    attachment_ids: Sequence[str],
    key: str,
    reply_to: str | None = None,
) -> dict:
    """Pure Linq V3 multipart message payload: one text part followed by ordered
    pre-uploaded media attachment_ids (at most 100 parts total, no consecutive
    text parts), with one message-level idempotency key and optional reply_to."""
    if not isinstance(text, str) or not 1 <= utf16_units(text) <= MAX_TEXT_UNITS:
        raise ValueError("text length out of range")
    if len(attachment_ids) > MAX_RELEASE_MEDIA:
        raise ValueError("too many message parts")
    for attachment_id in attachment_ids:
        if not _is_uuid(attachment_id):
            raise ValueError("attachment ids must be UUIDs")
    if not isinstance(key, str) or not _CURSOR.fullmatch(key) or len(key) > 255:
        raise ValueError("invalid idempotency key")
    if reply_to is not None and not _is_uuid(reply_to):
        raise ValueError("reply_to must be a UUID")
    parts: list[dict[str, str]] = [{"type": "text", "value": text}]
    for attachment_id in attachment_ids:
        parts.append({"type": "media", "attachment_id": attachment_id})
    message: dict[str, object] = {"parts": parts, "idempotency_key": key}
    if reply_to is not None:
        message["reply_to"] = {"message_id": reply_to}
    return {"message": message}


def sender_digest(sender: str, key: bytes) -> str:
    """A keyed digest of a sender for logs and status, never the sender itself."""
    return "s-" + hmac.new(key, sender.encode(), "sha256").hexdigest()[:16]


def _reply_to(out) -> str | None:
    """The row's reply target when it is a Linq message id. The host refuses a
    `reply_to` of a tapback event; this keeps any other id from wedging the
    outbox with a send Linq would refuse."""
    return out.reply_to if _is_uuid(out.reply_to) else None


def _is_uuid(value) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _https(
    method,
    target,
    body,
    headers,
    *,
    deadline=REQUEST_DEADLINE,
    clock=time.monotonic,
    host=LINQ_HOST,
):
    """One request within `deadline` seconds, to Linq's API host unless `host`
    names the presigned upload host of an attachment.

    Each socket operation waits at most the time left (and at most
    TIMEOUT_SECONDS), so a slow trickle cannot stretch the read past the deadline.
    The body is sent in SEND_SIZE pieces, each one such operation, so a large
    upload can use the whole deadline. Name resolution is not bounded by it.
    """
    end = clock() + deadline

    def left():
        remaining = end - clock()
        if remaining <= 0:
            raise TimeoutError("linq request deadline")
        return min(TIMEOUT_SECONDS, remaining)

    connection = HTTPSConnection(
        host,
        443,
        timeout=min(TIMEOUT_SECONDS, deadline),
        context=ssl.create_default_context(),
    )
    try:
        connection.connect()
        sock = connection.sock  # the response reads through this socket
        sock.settimeout(left())
        headers = dict(headers)
        if body:
            if not any(k.lower() == "content-length" for k in headers):
                headers["Content-Length"] = str(len(body))
            body = _pieces(body, sock, left)
        connection.request(method, target, body=body, headers=headers)
        sock.settimeout(left())
        response = connection.getresponse()
        data = bytearray()
        while len(data) <= MAX_BODY_BYTES:
            sock.settimeout(left())
            piece = response.read1(min(READ_SIZE, MAX_BODY_BYTES + 1 - len(data)))
            if not piece:
                break
            data += piece
        headers = {k.lower(): v for k, v in response.getheaders()}
        return response.status, headers, bytes(data)
    finally:
        connection.close()


def _pieces(body, sock, left):
    for start in range(0, len(body), SEND_SIZE):
        sock.settimeout(left())
        yield body[start : start + SEND_SIZE]


@dataclass(frozen=True)
class Upload:
    """A created attachment and its presigned upload, valid until `expires_at`.
    The URL is a credential: it is never logged or stored."""

    attachment_id: str
    url: str
    headers: Mapping[str, str]
    expires_at: datetime

    def __repr__(self):
        return "Upload()"


class Linq:
    """The Linq REST client. Every call is blocking; run it in a worker thread."""

    def __init__(
        self,
        config: Config,
        *,
        transport: Transport = _https,
        sleep: Callable[[float], None] = time.sleep,
        allow_send: bool = True,
    ):
        self._config = config
        self._transport = transport
        self._sleep = sleep
        self._allow_send = allow_send
        self._closed = Event()

    def close(self) -> None:
        """Prevent more requests and interrupt the retry wait."""
        self._closed.set()

    def __repr__(self):
        return f"Linq(send={'enabled' if self._allow_send else 'disabled'})"

    def list_phone_numbers(self) -> list[str]:
        """The account's line numbers, normalized (used only by `check`)."""
        data = self._request("GET", "phone_numbers", "/phone_numbers")
        numbers = data.get("phone_numbers")
        if not isinstance(numbers, list) or not all(
            isinstance(n, dict) for n in numbers
        ):
            raise LinqError("malformed")
        return [
            n for n in (normalize_handle(n.get("phone_number")) for n in numbers) if n
        ]

    def list_chats(self) -> list[dict]:
        """Chats between our line and the allowed sender, every page up to the cap."""
        query = {
            "from": self._config.line,
            "to": self._config.sender,
            "limit": PAGE_LIMIT,
        }
        chats, complete = self._pages("chats", "/chats", query, CHAT_PAGES)
        if not complete:
            raise LinqError("page_cap")
        return chats

    def list_messages(self, chat_id: str, since: datetime) -> Messages:
        """Page back from the newest message until one at or before `since`.

        Pass the adapter watermark minus `POLL_OVERLAP` as `since`, and dedupe the
        result by message id: a reconciled message can arrive late.
        """
        if not _is_uuid(chat_id):
            raise ValueError("chat id must be a UUID")
        if since.tzinfo is None:
            raise ValueError("since must be timezone-aware")
        path = f"/chats/{quote(chat_id, safe='')}/messages"
        records, complete = self._pages(
            "messages",
            path,
            {"limit": PAGE_LIMIT},
            MESSAGE_PAGES,
            # Newest first: the page's last record is its oldest. A reconciled
            # record earlier in the page does not end the read.
            lambda page: bool(
                page and (t := parse_time(page[-1].get("created_at"))) and t <= since
            ),
        )
        unique, seen = [], set()
        for record in records:
            key = record.get("id")
            if isinstance(key, str):
                if key in seen:
                    continue
                seen.add(key)
            unique.append(record)
        times = [t for t in (parse_time(r.get("created_at")) for r in records) if t]
        order = None
        if len(set(times)) > 1 and times in (
            sorted(times),
            sorted(times, reverse=True),
        ):
            order = times[0] > times[-1]
        floor = datetime.min.replace(tzinfo=UTC)
        unique.sort(
            key=lambda r: (parse_time(r.get("created_at")) or floor, str(r.get("id")))
        )
        return Messages(tuple(unique), complete, order)

    def send_text(
        self, chat_id: str, text: str, key: str, reply_to: str | None = None
    ) -> str:
        """Send one text to an existing chat; return the Linq message id.

        Retries reuse the same idempotency key, so a resend never makes a second text.
        `reply_to` (a message id of the chat) sends it as an iMessage reply to it.
        """
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        if not _is_uuid(chat_id):
            raise ValueError("chat id must be a UUID")
        if not isinstance(text, str) or not 1 <= utf16_units(text) <= MAX_TEXT_UNITS:
            raise ValueError("text length out of range")
        return self._send_part(chat_id, {"type": "text", "value": text}, key, reply_to)

    def send_link(
        self, chat_id: str, url: str, key: str, reply_to: str | None = None
    ) -> str:
        """Send one public https URL as a link part (a rich preview); return the
        Linq message id. Like `send_text`, a retry reuses the key."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        if not _is_uuid(chat_id):
            raise ValueError("chat id must be a UUID")
        if preview_link(url) != url:
            raise ValueError("not a public https link")
        return self._send_part(chat_id, {"type": "link", "value": url}, key, reply_to)

    def send_media(
        self, chat_id: str, attachment_id: str, key: str, reply_to: str | None = None
    ) -> str:
        """Send one pre-uploaded attachment to an existing chat; return the Linq
        message id. Like `send_text`, a retry reuses the key."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        if not _is_uuid(chat_id) or not _is_uuid(attachment_id):
            raise ValueError("chat and attachment ids must be UUIDs")
        return self._send_part(
            chat_id, {"type": "media", "attachment_id": attachment_id}, key, reply_to
        )

    # Dormant NM-283 S3 multipart send primitive (activated in S4).
    def send_multipart(
        self,
        chat_id: str,
        text: str,
        attachment_ids: Sequence[str],
        key: str,
        reply_to: str | None = None,
    ) -> str:
        """Send one coalesced text part plus ordered uploaded attachments in one
        idempotent Linq POST; return the Linq message id."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        if not _is_uuid(chat_id):
            raise ValueError("chat id must be a UUID")
        body = build_multipart_message_body(text, attachment_ids, key, reply_to)
        data = self._request(
            "POST", "send", f"/chats/{quote(chat_id, safe='')}/messages", payload=body
        )
        message = data.get("message")
        if data.get("chat_id", chat_id) != chat_id or not isinstance(message, dict):
            raise LinqError("malformed")
        if not _is_uuid(message.get("id")):
            raise LinqError("malformed")
        return message["id"]

    def _send_part(self, chat_id: str, part: dict, key: str, reply_to=None) -> str:
        if not isinstance(key, str) or not _CURSOR.fullmatch(key) or len(key) > 255:
            raise ValueError("invalid idempotency key")
        if reply_to is not None and not _is_uuid(reply_to):
            raise ValueError("reply_to must be a UUID")
        body = {"message": {"parts": [part], "idempotency_key": key}}
        if reply_to is not None:
            body["message"]["reply_to"] = {"message_id": reply_to}
        data = self._request(
            "POST", "send", f"/chats/{quote(chat_id, safe='')}/messages", payload=body
        )
        message = data.get("message")
        if data.get("chat_id", chat_id) != chat_id or not isinstance(message, dict):
            raise LinqError("malformed")
        if not _is_uuid(message.get("id")):
            raise LinqError("malformed")
        return message["id"]

    def delivery_status(self, message_id: str) -> str:
        """The current `delivery_status` of one sent message (GET only)."""
        if not _is_uuid(message_id):
            raise ValueError("message id must be a UUID")
        data = self._request(
            "GET", "message", f"/messages/{quote(message_id, safe='')}"
        )
        status = data.get("delivery_status")
        if data.get("id", message_id) != message_id or status not in DELIVERY_STATUSES:
            raise LinqError("malformed")
        return status

    def create_attachment(self, filename: str, content_type: str, size: int) -> Upload:
        """Pre-upload step 1: an attachment id and its presigned upload.

        Not retried: a lost answer leaves an unused attachment, and the next
        drain creates another."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        body = {"filename": filename, "content_type": content_type, "size_bytes": size}
        data = self._request(
            "POST", "attachments", "/attachments", payload=body, retries=0
        )
        url, headers = data.get("upload_url"), data.get("required_headers", {})
        parts = urlsplit(url) if isinstance(url, str) else None
        expires = parse_time(data.get("expires_at"))
        if (
            not _is_uuid(data.get("attachment_id"))
            or parts is None
            or parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.port not in (None, 443)
            or not isinstance(headers, dict)
            or len(headers) > 16
            or not all(
                isinstance(k, str) and isinstance(v, str) and len(k) + len(v) < 4096
                for k, v in headers.items()
            )
            or expires is None
        ):
            raise LinqError("malformed")
        return Upload(data["attachment_id"], url, headers, expires)

    def upload_attachment(self, upload: Upload, data: bytes) -> None:
        """Pre-upload step 2: PUT the bytes to the presigned URL with exactly its
        required headers. No API key goes to that host. One attempt."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        if self._closed.is_set():
            raise LinqError("closed")
        parts = urlsplit(upload.url)
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        try:
            status, headers, body = self._transport(
                "PUT",
                target or "/",
                data,
                dict(upload.headers),
                deadline=UPLOAD_SECONDS,
                host=parts.hostname,
            )
        except OSError, HTTPException:
            raise LinqError("network") from None
        if not 200 <= status < 300:
            raise _error(status, headers, body)

    def delete_attachment(self, attachment_id: str) -> None:
        """Delete an attachment from Linq's storage; gone already is done."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        if not _is_uuid(attachment_id):
            raise ValueError("attachment id must be a UUID")
        try:
            self._request(
                "DELETE", "attachments", f"/attachments/{quote(attachment_id)}"
            )
        except LinqError as error:
            if error.reason != "not_found":
                raise

    def chat_action(self, action: str, chat_id: str) -> None:
        """One best-effort chat action (`CHAT_ACTIONS`): a read receipt, typing
        start or stop, or the operator's contact card share. One attempt within
        COSMETIC_SECONDS; any 2xx is success. A failure raises LinqError (a 429
        carries its Retry-After) and the caller decides on a retry. Send-capable
        clients only, like `send_text`."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        if not _is_uuid(chat_id):
            raise ValueError("chat id must be a UUID")
        if self._closed.is_set():
            raise LinqError("closed")
        method, leaf = CHAT_ACTIONS[action]
        target = f"{API_PREFIX}/chats/{quote(chat_id, safe='')}/{leaf}"
        headers = {
            "Authorization": f"Bearer {self._config.api_key}",
            "Accept": "application/json",
            "User-Agent": "neenmachine-agent",
        }
        try:
            status, response_headers, data = self._transport(
                method, target, None, headers, deadline=COSMETIC_SECONDS
            )
        except OSError, HTTPException:
            raise LinqError("network") from None
        if not 200 <= status < 300:
            raise _error(status, response_headers, data)

    def get_message(self, message_id: str) -> dict:
        """One message record by id, with its reactions."""
        if not _is_uuid(message_id):
            raise ValueError("message id must be a UUID")
        data = self._request("GET", "message", f"/messages/{quote(message_id)}")
        record = data.get("message", data)
        if not isinstance(record, dict) or record.get("id") != message_id:
            raise LinqError("malformed")
        return record

    def react(self, message_id: str, reaction: str) -> None:
        """Add one built-in tapback to a message. Linq has no idempotency key
        for it, but adding the tapback a message already has changes nothing,
        so a retry or a resend after a restart is harmless."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        if not _is_uuid(message_id) or reaction not in TAPBACK_TYPES:
            raise ValueError("invalid reaction")
        self._request(
            "POST",
            "reactions",
            f"/messages/{quote(message_id)}/reactions",
            payload={"operation": "add", "type": reaction},
        )

    def list_webhook_subscriptions(self) -> list[dict]:
        """Every webhook subscription of the account (GET only)."""
        data = self._request("GET", "webhook_subscriptions", "/webhook-subscriptions")
        items = data.get("subscriptions")
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise LinqError("malformed")
        return items

    def create_webhook_subscription(self, body: dict) -> dict:
        """Create one subscription. Never retried: a lost answer must not make two."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        return self._request(
            "POST",
            "webhook_subscriptions",
            "/webhook-subscriptions",
            payload=body,
            retries=0,
        )

    def update_webhook_subscription(self, subscription_id: str, body: dict) -> dict:
        """Change one subscription in place (PUT); its signing secret stays."""
        if not self._allow_send:
            raise SendDisabled("this client is GET-only")
        return self._request(
            "PUT",
            "webhook_subscriptions",
            f"/webhook-subscriptions/{quote(subscription_id, safe='')}",
            payload=body,
        )

    def _pages(self, endpoint, path, query, cap, stop=None):
        """Read up to `cap` pages; return the records and whether the read finished
        (no next page, or `stop` held for a page)."""
        records, cursors = [], set()
        for _ in range(cap):
            data = self._request("GET", endpoint, path, query=query)
            page, cursor = data.get(endpoint), data.get("next_cursor")
            if not isinstance(page, list) or not all(isinstance(r, dict) for r in page):
                raise LinqError("malformed")
            if cursor is not None and (
                not isinstance(cursor, str) or not _CURSOR.fullmatch(cursor)
            ):
                raise LinqError("malformed")
            records += page
            if cursor is None or (stop is not None and stop(page)):
                return records, True
            if cursor in cursors:
                raise LinqError("malformed")
            cursors.add(cursor)
            query = {**query, "cursor": cursor}
        return records, False

    def _request(
        self, method, endpoint, path, *, query=None, payload=None, retries=RETRIES
    ) -> dict:
        if method != "GET" and not self._allow_send:
            raise SendDisabled("this client is GET-only")
        target = API_PREFIX + path + (f"?{urlencode(query)}" if query else "")
        headers = {
            "Authorization": f"Bearer {self._config.api_key}",
            "Accept": "application/json",
            "User-Agent": "neenmachine-agent",
        }
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode()
        for attempt in range(retries + 1):
            if self._closed.is_set():
                raise LinqError("closed")
            try:
                status, response_headers, data = self._transport(
                    method, target, body, headers
                )
            except OSError, HTTPException:
                error = LinqError("network")
            else:
                if 200 <= status < 300:
                    _LOG.debug("linq %s %s status=%s", method, endpoint, status)
                    return _json_object(data) if data or status != 204 else {}
                error = _error(status, response_headers, data)
            _LOG.warning(
                "linq %s %s failed reason=%s status=%s attempt=%s",
                method,
                endpoint,
                error.reason,
                error.status,
                attempt,
            )
            delay = _retry_delay(error, attempt)
            if delay is None or attempt == retries:
                raise error
            if self._sleep is time.sleep:
                self._closed.wait(delay)
            else:
                self._sleep(delay)
        raise AssertionError("unreachable")


def _json_object(data: bytes) -> dict:
    if len(data) > MAX_BODY_BYTES:
        raise LinqError("too_large")
    try:
        value = json.loads(data)
    except ValueError, RecursionError:
        raise LinqError("malformed") from None
    if not isinstance(value, dict):
        raise LinqError("malformed")
    return value


def _error(status, headers, data) -> LinqError:
    code = trace_id = retry_after = None
    try:
        value = json.loads(data) if len(data) <= MAX_BODY_BYTES else None
    except ValueError, RecursionError:
        value = None
    if isinstance(value, dict):
        detail = value.get("error")
        if isinstance(detail, dict):
            if isinstance(detail.get("code"), int) and not isinstance(
                detail["code"], bool
            ):
                code = detail["code"]
            if isinstance(detail.get("retry_after"), int):
                retry_after = detail["retry_after"]
        if isinstance(value.get("trace_id"), str) and _TRACE.fullmatch(
            value["trace_id"]
        ):
            trace_id = value["trace_id"]
    header = {k.lower(): v for k, v in headers.items()}.get("retry-after", "")
    if header.isdigit():
        retry_after = int(header)
    if status == 401:
        reason = "unauthorized"
    elif status == 403:
        reason = "opted_out" if code == 2024 else "forbidden"
    elif status == 404:
        reason = "not_found"
    elif code in {2009, 2022} and 400 <= status < 500 and status != 429:
        reason = "transient"
    elif status == 429:
        reason = "rate_limited"
    elif status >= 500:
        reason = "server_error"
    elif 400 <= status < 500:
        reason = "rejected"
    else:
        reason = "unexpected_status"
    return LinqError(
        reason, status=status, code=code, trace_id=trace_id, retry_after=retry_after
    )


def _retry_delay(error: LinqError, attempt: int) -> float | None:
    if error.reason in ("network", "server_error", "transient"):
        return float(2**attempt)
    if error.reason == "rate_limited":
        if error.retry_after is None:
            return float(2**attempt)
        if 0 <= error.retry_after <= MAX_RETRY_AFTER_SECONDS:
            return float(error.retry_after)
    return None


# The S5A-2 poll adapter. One task polls Linq every POLL_SECONDS, decides each
# inbound message once, and texts the channel's outbound rows. Its tables hold
# keyed digests of chat and message ids, never the ids, numbers, or text: the
# core tables are the only store of those.

POLL_SECONDS = 300  # the backstop: a verified webhook wakes the poll at once
WAKE_FOLLOW_UP_SECONDS = 15  # one more poll after a wake: the list API can lag
OUTBOX_SECONDS = 2
# Linq allows 30 texts per 60 s per sender-recipient pair (429, code 1007).
# One text per 3 s per chat is at most 20 per 60 s: a third of the limit spare
# for notices and a restart. A reply is never cut: a runaway one past
# RUNAWAY_PARTS texts (180,000 units) is still sent whole, one text per 30 s.
SEND_SPACING_SECONDS = 3
RUNAWAY_PARTS = 100
RUNAWAY_SPACING_SECONDS = 30
BACKOFF_FLOOR, BACKOFF_CEILING = 30, 300
# Each text or file part Linq accepted is checked for its delivery status for
# DELIVERY_WINDOW after its send: Linq reports a failure within seconds to
# minutes, and an SMS fallback never reports delivered, so a part still quiet
# at the end of the window counts as done. The poll pass (every POLL_SECONDS,
# and at once on a `message.failed` wake) makes at most STATUS_CHECKS GETs,
# and checks one part at most once per STATUS_RECHECK: at most 30 GETs per
# part. A failed part is sent once more with a new key; a second failure, or a
# reply the outbox drops, gets one host notice in the web transcript.
DELIVERY_WINDOW = timedelta(minutes=30)
STATUS_RECHECK = timedelta(seconds=60)
STATUS_CHECKS = 10
DELIVERED = frozenset({"delivered", "received", "read"})
# A status GET that fails for this part alone (Linq lost the message, or its
# answer does not parse): the part waits its recheck; other errors end the pass.
CHECK_GONE = frozenset({"not_found", "malformed", "too_large", "invalid"})
DELIVERY_NOTICE = "imessage delivery failed: {}"
NOTICE_PREVIEW = 80
HOUR_LIMIT, DAY_LIMIT = 30, 50
TYPING_REFRESH = timedelta(seconds=60)  # Linq shows typing for about 85-90 s
# Every queued iMessage text head debounces BURST_DEBOUNCE after the latest
# consecutive same-chat non-tapback text; the sender's typing webhook extends
# that wait up to HOLD_MAX from head.sent_at.
TYPING_STARTED = "chat.typing_indicator.started"
TYPING_STOPPED = "chat.typing_indicator.stopped"
SUBSCRIBED_EVENTS = (
    WAKE_EVENT,
    MESSAGE_FAILED,
    REACTION_EVENT,
    TYPING_STARTED,
    TYPING_STOPPED,
)
BURST_DEBOUNCE = timedelta(seconds=3)  # quiet gap after the latest burst text
SENDER_TYPING_TTL = timedelta(seconds=30)  # a start without refresh expires
HOLD_MAX = timedelta(seconds=20)  # whole base+typing clamp from head.sent_at
COSMETIC_QUEUE = 16
MAX_INBOUND_UNITS = 8000
PRESENTATION = Presentation(
    format="plain_text", verbosity="short", max_chunk_chars=CHUNK_UNITS
)
# One fixed text per triggering message. `stop` records a stop that acted: the
# turn's projection sends its fixed stop notice, so this sends nothing.
NOTICES = {
    "queued": "queued behind current work",
    "limit": "message limit reached; try again later",
    "attachment": "text only for now; please send it as text",
    "too_long": "that message is too long; please send a shorter one",
    "nothing_running": "nothing is running",
    "stop": None,
}
# Linq will never accept this text for this chat: drop it so it cannot block the
# outbox. `opted_out` is the carrier opt-out (403, code 2024).
UNDELIVERABLE = ("opted_out", "rejected", "not_found")
_REASONS = {
    "config_invalid",
    "internal_error",
    "linq_backoff",
    "poll_gap",
    "engine_unavailable",
    "admission_invalid",
    *(
        f"linq_{reason}"
        for reason in (
            "unauthorized",
            "forbidden",
            "opted_out",
            "not_found",
            "rate_limited",
            "server_error",
            "rejected",
            "unexpected_status",
            "transient",
            "network",
            "malformed",
            "page_cap",
            "too_large",
        )
    ),
}
_COUNT_KEYS = {
    "accepted",
    "carrier_stops",
    "cosmetic_dropped",
    "cosmetic_failed",
    "cosmetic_sent",
    "delivery_check_failed",
    "delivery_checked",
    "delivery_failed",
    "delivery_noted",
    "delivery_retried",
    "dropped",
    "gaps",
    "hints_dropped",
    "limited",
    "link_refused",
    "media_delete_failed",
    "outbound_sent",
    "refused",
    "typing_held",
    "typing_ignored",
    "typing_started",
    "typing_stopped",
    *(f"notice_{kind}" for kind in NOTICES),
}
_STATUS_COUNT_CAP = 2**31 - 1

_ADAPTER_SCHEMA = (
    # The digest key is the adapter's own random key, independent of the API key,
    # so a key rotation keeps every digest (and the D9 counts) stable.
    """CREATE TABLE IF NOT EXISTS imessage_state (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        digest_key BLOB NOT NULL, enabled_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS imessage_sync (
        external_thread TEXT PRIMARY KEY, floor_at TEXT NOT NULL,
        latest_created_at TEXT, latest_message_id TEXT, latest_stop_at TEXT,
        last_success_at TEXT, retry_at TEXT, retry_delay_seconds INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS imessage_admission (
        external_message_id TEXT PRIMARY KEY, sender_digest TEXT NOT NULL,
        accepted_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS imessage_admission_window
        ON imessage_admission(sender_digest, accepted_at)""",
    """CREATE TABLE IF NOT EXISTS imessage_limit_notice (
        sender_digest TEXT PRIMARY KEY, reserved_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS imessage_notices (
        external_message_id TEXT PRIMARY KEY, kind TEXT NOT NULL, sent_at TEXT
    )""",
    # How many texts of an unacknowledged outbound reply Linq accepted, so a
    # restart goes on with the next one; deleted after the ack.
    """CREATE TABLE IF NOT EXISTS imessage_progress (
        outbound TEXT PRIMARY KEY, sent_parts INTEGER NOT NULL
    )""",
    # The Linq attachment of an unacknowledged media row, how far it got
    # (`created`, `uploaded`, `sent`; both null before a create), and its
    # failed attempts: a restart after the upload sends it without a second
    # upload. Deleted after the ack.
    """CREATE TABLE IF NOT EXISTS imessage_media (
        outbound TEXT PRIMARY KEY, attachment_id TEXT, phase TEXT,
        failures INTEGER NOT NULL DEFAULT 0
    )""",
    # Each part Linq accepted in the last DELIVERY_WINDOW, keyed by the outbound
    # row id (a host key, not a Linq or person id). `message_id` is the Linq id
    # of its newest send, kept only for the status GET and deleted with the row;
    # it is null while the one retry (`attempt` 1) is reserved and unsent. A
    # media part keeps its Linq attachment so a retry can send it again.
    """CREATE TABLE IF NOT EXISTS imessage_delivery (
        outbound TEXT NOT NULL, part INTEGER NOT NULL, message_id TEXT,
        attachment_id TEXT, attempt INTEGER NOT NULL DEFAULT 0,
        sent_at TEXT NOT NULL, checked_at TEXT, PRIMARY KEY (outbound, part)
    )""",
    # Attachments to delete from Linq after DELETE_AFTER_SEND: sent ones, and
    # ones of a row that ended unsent (dropped or stopped).
    """CREATE TABLE IF NOT EXISTS imessage_attachment_trash (
        attachment_id TEXT PRIMARY KEY, delete_after TEXT NOT NULL
    )""",
    # Per-medium upload/drop durability for one coalesced multipart reply release.
    """CREATE TABLE IF NOT EXISTS imessage_release_media (
        release_id TEXT NOT NULL,
        message_media_id TEXT NOT NULL,
        attachment_id TEXT,
        phase TEXT NOT NULL CHECK (phase IN ('pending','created','uploaded','dropped')),
        failures INTEGER NOT NULL DEFAULT 0,
        terminal_reason TEXT,
        created_at TEXT,
        uploaded_at TEXT,
        dropped_at TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (release_id, message_media_id)
    )""",
)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _initialize(db, now):
    for statement in _ADAPTER_SCHEMA:
        db.execute(statement)
    db.execute(
        "INSERT OR IGNORE INTO imessage_state VALUES (1,?,?)", (os.urandom(32), now)
    )
    db.execute("UPDATE imessage_state SET enabled_at=max(enabled_at,?)", (now,))
    row = db.execute("SELECT digest_key,enabled_at FROM imessage_state").fetchone()
    db.execute("UPDATE imessage_sync SET floor_at=max(floor_at,?)", (row[1],))
    return bytes(row[0]), row[1]


def _sync(db, thread, floor):
    db.execute(
        "INSERT OR IGNORE INTO imessage_sync(external_thread,floor_at) VALUES (?,?)",
        (thread, floor),
    )
    return dict(
        db.execute(
            "SELECT * FROM imessage_sync WHERE external_thread=?", (thread,)
        ).fetchone()
    )


def _admit(db, message, sender, now):
    """D9: count and admit once, or refuse."""
    if db.execute(
        "SELECT 1 FROM imessage_admission WHERE external_message_id=?", (message,)
    ).fetchone():
        return True
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    hour, today = db.execute(
        """SELECT count(*) FILTER (WHERE accepted_at>?), count(*) FILTER (WHERE accepted_at>=?)
        FROM imessage_admission WHERE sender_digest=?""",
        (_iso(now - timedelta(hours=1)), _iso(day), sender),
    ).fetchone()
    if hour >= HOUR_LIMIT or today >= DAY_LIMIT:
        return False
    db.execute(
        "INSERT INTO imessage_admission VALUES (?,?,?)", (message, sender, _iso(now))
    )
    return True


def _reserve_limit_notice(db, message, sender, now):
    stamp = _iso(now)
    # Mark every refusal terminal, even when its text is suppressed. Reserve
    # before sending so a lost response or restart cannot choose a second text.
    if not db.execute(
        "INSERT OR IGNORE INTO imessage_notices VALUES (?,'limit',?)", (message, stamp)
    ).rowcount:
        return False
    return bool(
        db.execute(
            """INSERT INTO imessage_limit_notice VALUES (?,?)
        ON CONFLICT(sender_digest) DO UPDATE SET reserved_at=excluded.reserved_at
        WHERE imessage_limit_notice.reserved_at<=?""",
            (sender, stamp, _iso(now - timedelta(hours=1))),
        ).rowcount
    )


def _track(db, outbound, part, message_id, attachment, now):
    """Start the status check of one part Linq accepted (a repeat keeps the first)."""
    db.execute(
        """INSERT OR IGNORE INTO imessage_delivery(outbound,part,message_id,
        attachment_id,sent_at) VALUES (?,?,?,?,?)""",
        (outbound, part, message_id, attachment, _iso(now)),
    )


# How many texts a turn has queued: its host rows, unheld `message` calls, and
# any non-dropped coalesced reply release.
_TURN_TEXTS = """(SELECT count(*) FROM main_thread_outbound WHERE event_id={0})
    + (SELECT count(*) FROM main_thread_messages m
       WHERE m.event_id={0}
         AND NOT EXISTS (SELECT 1 FROM main_thread_message_holds h WHERE h.message_id=m.id))
    + (SELECT count(*) FROM main_thread_reply_releases r
       WHERE r.head_id={0} AND coalesce(r.outcome,'')!='dropped')"""


def _typing_view(db):
    """The active text turn, if any: its event id, chat, and how many texts it
    has queued (0 when none)."""
    row = db.execute(
        f"""SELECT e.id,e.external_thread,{_TURN_TEXTS.format("e.id")}
        FROM main_thread_events e
        WHERE e.state IN ('dispatching','running') AND e.channel='imessage'"""
    ).fetchone()
    return None if row is None else tuple(row)


def _typing_end(db, event):
    """How a turn that showed typing ended: how many texts it queued, and
    whether a stop ended it."""
    row = db.execute(
        f"""SELECT {_TURN_TEXTS.format("?")},
            EXISTS(SELECT 1 FROM main_thread_terminals WHERE event_id=? AND reason IN
            ({",".join("?" * len(STOP_REASONS))}))""",
        (event, event, event, event, *STOP_REASONS),
    ).fetchone()
    return row[0], bool(row[1])


@dataclass
class _Typing:
    event: str
    chat: str
    posted_at: datetime
    seq: int  # how many texts the turn had queued when typing last started


class _Cosmetics:
    """Best-effort read receipts and typing for one adapter run.

    One task sends them in order from a queue of at most COSMETIC_QUEUE items,
    coalesced per chat: a newer typing action replaces a waiting one. A failure
    is only counted; nothing here touches event state, the watermark, or backoff.
    """

    def __init__(self, counts: Counter):
        self._counts = counts
        self._pending: dict[tuple[str, str], str] = {}
        self._ready = asyncio.Event()

    def put(self, chat: str, action: str) -> None:
        key = (chat, "read" if action == "read" else "typing")
        if key not in self._pending and len(self._pending) >= COSMETIC_QUEUE:
            self._counts["cosmetic_dropped"] += 1
            return
        self._pending[key] = action
        self._ready.set()

    async def run(self, linq: Linq) -> None:
        """Send until cancelled."""
        while True:
            await self._ready.wait()
            await self.drain(linq)

    async def drain(self, linq: Linq) -> None:
        """Send every waiting action, oldest first."""
        while self._pending:
            key = next(iter(self._pending))
            await send_cosmetic(linq, self._pending.pop(key), key[0], self._counts)
        self._ready.clear()


async def send_cosmetic(
    linq: Linq, action: str, chat: str, counts: Counter, *, retry: bool = True
) -> None:
    """One chat action; with `retry`, a 429 with Retry-After gets one more try.
    Never raises except on cancellation."""
    for attempt in range(2 if retry else 1):
        task = asyncio.create_task(asyncio.to_thread(linq.chat_action, action, chat))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Join the worker: COSMETIC_SECONDS bounds it.
            await asyncio.gather(task, return_exceptions=True)
            raise
        except LinqError as error:
            wait = error.retry_after
            if (
                attempt == 0
                and error.reason == "rate_limited"
                and wait is not None
                and 0 <= wait <= MAX_RETRY_AFTER_SECONDS
            ):
                await asyncio.sleep(wait)
                continue
            _LOG.warning("imessage %s failed reason=%s", action, error.reason)
        except Exception as error:  # noqa: BLE001 - cosmetics never fail the channel
            _LOG.warning("imessage %s failed error=%s", action, type(error).__name__)
        else:
            counts["cosmetic_sent"] += 1
            return
        counts["cosmetic_failed"] += 1
        return


class _Halt(Exception):
    """Stop this chat's pass at the current message; keep the watermark before it."""

    def __init__(self, reason, *, linq=False):
        super().__init__(reason)
        self.reason = reason
        self.linq = linq


class _Pending(Exception):
    """A voice note of this chat still transcribes: end the chat's pass before it,
    so later messages wait for it (FIFO) and are read again by the next poll."""


@dataclass(frozen=True)
class _Voice:
    """A message with a voice note, saved and transcribed off the adapter loop."""

    task: asyncio.Task  # inbox.save; its result is the message's media lines
    cancel: inbox.Cancel  # set at shutdown: kills transcription / closes connections
    chat: str
    message: Inbound


class IMessageAdapter:
    """The poll adapter on the main-thread service.

    `service` is the MainThreadService: `enqueue`, `stop_chat`, and its
    thread's `queue`, `next_outbound`, and `ack_outbound`. A text has the same
    authority as a web message; there are no approvals, so "yes" is plain text.
    """

    def __init__(
        self,
        service,
        *,
        environ: Mapping[str, str] | None = None,
        transport: Transport = _https,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        media_opener: Callable | None = None,
        transcriber: Transcriber | None = None,
        documents_client: DocumentsClient | None = None,
    ):
        self.service = service
        self._media_opener = media_opener
        self._transcriber = transcriber or Transcriber()
        if documents_client is not None:
            self._documents_client = documents_client
        else:
            manifests = getattr(getattr(service, "tools", None), "manifests", None)
            manifest = (
                manifests.get("documents") if isinstance(manifests, Mapping) else None
            )
            self._documents_client = DocumentsClient(manifest=manifest)
        self._pruned_at: datetime | None = None
        self._environ = environ
        self._transport = transport
        self._sleep = sleep
        self._now = now
        self._config = self._linq = self._key = self._enabled_at = None
        self._retry_at = None
        self._delay = 0
        self._state = "disabled"
        self._reason = None
        self._direct_chats: frozenset[str] | None = None
        self._last_success = None
        self._counts = Counter()
        self._sent_at: dict[str, datetime] = {}  # chat id -> its last text
        self._paced: float | None = None  # seconds until the outbox may send
        self._parts: tuple[tuple, list[str]] | None = None  # the row in send
        # outbound id -> its created Upload and the bytes, until the PUT holds
        self._uploads: dict[str, tuple[Upload, bytes]] = {}
        # (release_id, message_media_id) -> cached Upload and bytes until PUT commits
        self._release_uploads: dict[tuple[str, str], tuple[Upload, bytes]] = {}
        self._running = False
        self._woken = asyncio.Event()
        self._failed_wake = False  # the next status pass ignores STATUS_RECHECK
        self._cosmetics: _Cosmetics | None = None
        self._typing: _Typing | None = None
        self._hints: dict[str, None] = {}  # message ids to read for a tapback
        self._sender_typing: datetime | None = None  # last verified start
        self._sender_typing_chat: str | None = None  # chat of that start
        # The last discovered direct chats: unlike _direct_chats, kept during a
        # poll, so a typing hint that arrives while a poll runs still counts.
        self._typing_chats: frozenset[str] = frozenset()
        self._polls = 0  # polls started
        # message digest -> its voice note task, one running at a time; the
        # poll after its end (the end wakes it) admits the message.
        self._voices: dict[str, _Voice] = {}
        # A typing stop ends the hold only after this poll: a text sent with
        # the stop must be admitted first, to join the held text's turn.
        self._release_after: int | None = None
        self.webhooks = Webhooks(
            {
                WAKE_EVENT: lambda _data: self.wake(),
                MESSAGE_FAILED: self._failed,
                REACTION_EVENT: self._reaction,
                TYPING_STARTED: lambda data: self._typing_hint(data, True),
                TYPING_STOPPED: lambda data: self._typing_hint(data, False),
            },
            environ=environ,
            now=now,
        )

    def __repr__(self):
        return f"IMessageAdapter(state={self._state})"

    def status(self) -> dict:
        """Counts, timestamps, and reason codes only."""
        return {
            "state": self._state,
            "reason": self._reason,
            "chats": len(self._direct_chats or ()),
            "last_success_at": self._last_success,
            "retry_at": self._retry_at and _iso(self._retry_at),
            "counts": {
                key: min(self._counts[key], _STATUS_COUNT_CAP)
                for key in sorted(_COUNT_KEYS & self._counts.keys())
            },
            **self.webhooks.status(),
        }

    def wake(self) -> bool:
        """Poll now and once more WAKE_FOLLOW_UP_SECONDS later; false when not running.

        Wakes coalesce: any number during a poll cause at most one more poll."""
        if not self._running:
            return False
        self._woken.set()
        return True

    def _failed(self, _data: dict | None) -> bool:
        """A verified `message.failed` webhook wakes the poll, and the next status
        pass also checks parts checked less than STATUS_RECHECK ago. The flag is
        set even while stopped, so a failure during a restart still widens the
        next pass."""
        self._failed_wake = True
        return self.wake()

    def _reaction(self, data: dict | None) -> bool:
        """A verified reaction webhook wakes the poll. It names the message it is
        on (`data.message_id`): the next poll reads that message from the API (at
        most HINTS waiting), since a tapback on an older text is outside the
        poll's window. The id is only a hint."""
        if not self._running:
            return False
        message_id = data.get("message_id") if data is not None else None
        if _is_uuid(message_id):
            self._hint(message_id)
        return self.wake()

    def _typing_hint(self, data: dict | None, started: bool) -> bool:
        """A verified typing webhook. Only `data.chat_id` is read, and only to
        compare it with the polled direct chats of the allowed sender: it is
        never logged, stored, or sent. A typing hint for any other chat, or
        while the adapter is not running, is ignored."""
        chat = data.get("chat_id") if data is not None else None
        if not (self._running and isinstance(chat, str) and chat in self._typing_chats):
            self._counts["typing_ignored"] += 1
            return False
        if started:
            self._counts["typing_started"] += 1
            self._sender_typing = self._now()
            self._sender_typing_chat = chat
            self._release_after = None
        else:
            # Poll first: the stop can come with a text not yet admitted.
            self._counts["typing_stopped"] += 1
            self._release_after = self._polls + 1
            self.wake()
        return True

    def dispatch_hold(self, queued: list[dict]) -> float:
        """Seconds the main thread should wait before claiming the head of
        `queued` (dispatch order), or 0 to claim now.

        Waits only when the head is an iMessage text (never a tapback). For
        the contiguous same-chat non-tapback run headed by `queued[0]`, the
        base debounce is BURST_DEBOUNCE after the latest text's durable
        `sent_at`, an active typing hint extends up to SENDER_TYPING_TTL when
        no non-joinable boundary is already queued behind the run, and the
        entire base+typing deadline is clamped to head.sent_at + HOLD_MAX.
        """
        if not queued or queued[0]["channel"] != "imessage" or queued[0].get("tapback"):
            return 0.0
        now = self._now()
        head = queued[0]
        head_thread = head.get("external_thread")
        latest = head
        has_boundary = False
        for item in queued[1:]:
            if (
                item["channel"] != "imessage"
                or item.get("tapback")
                or item.get("external_thread") != head_thread
            ):
                has_boundary = True
                break
            latest = item
        head_sent = datetime.fromisoformat(head["sent_at"])
        latest_sent = datetime.fromisoformat(latest["sent_at"])
        cap = head_sent + HOLD_MAX
        base = latest_sent + BURST_DEBOUNCE
        typing = self._sender_typing
        typing_active = (
            not has_boundary
            and typing is not None
            and typing >= latest_sent
            and (
                head_thread is None
                or self._sender_typing_chat is None
                or head_thread == self._sender_typing_chat
            )
        )
        typing_deadline = typing + SENDER_TYPING_TTL if typing_active else base
        deadline = min(cap, max(base, typing_deadline))
        wait = max(0.0, (deadline - now).total_seconds())
        if typing_active and deadline > base and wait > 0:
            self._counts["typing_held"] += 1
        return wait

    def _hint(self, message_id):
        """Queue one message id to read, at most HINTS waiting; count a drop."""
        if message_id in self._hints or len(self._hints) < HINTS:
            self._hints[message_id] = None
        else:
            self._counts["hints_dropped"] += 1

    def configure(self) -> bool:
        """Parse the settings; true only when enabled and every secret parses."""
        environ = os.environ if self._environ is None else self._environ
        if environ.get(ENABLED_ENV) != "true":
            return False
        try:
            config = Config.from_env(environ)
        except ConfigError:
            self._state, self._reason = "disabled", "config_invalid"
            return False
        self._config = config
        self._linq = Linq(config, transport=self._transport, sleep=self._sleep)
        self._cosmetics = _Cosmetics(self._counts)
        self._typing = None
        self._sender_typing = None
        self._sender_typing_chat = None
        self._typing_chats = frozenset()
        self._release_after = None
        self._key = None
        self._enabled_at = _iso(self._now())
        self._direct_chats = None
        self._retry_at, self._delay = None, 0
        self._state, self._reason = "starting", None
        return True

    async def run(self, stop: asyncio.Event) -> None:
        """Poll and send until `stop`. Nothing raises out of it."""
        if not self.configure():
            _LOG.info("imessage adapter disabled reason=%s", self._reason)
            return
        self._running = True
        stopped = asyncio.create_task(stop.wait())
        cosmetics = asyncio.create_task(self._cosmetics.run(self._linq))
        try:
            loop = asyncio.get_running_loop()
            next_poll, follow_up = loop.time(), None
            while not stop.is_set():
                if self._woken.is_set():
                    self._woken.clear()
                    next_poll = loop.time()
                    follow_up = next_poll + WAKE_FOLLOW_UP_SECONDS
                if loop.time() >= next_poll:
                    await self._guard(self.poll)
                    now = loop.time()
                    next_poll = now + POLL_SECONDS
                    if follow_up is not None and follow_up <= now:
                        follow_up = None
                    elif follow_up is not None:
                        next_poll = min(next_poll, follow_up)
                await self._guard(self.drain)
                await self._guard(self.prune)
                try:
                    await self.typing()
                except Exception as exc:  # noqa: BLE001 - cosmetics never back off
                    _LOG.warning("imessage typing failed error=%s", type(exc).__name__)
                    self._counts["cosmetic_failed"] += 1
                wait = max(
                    0,
                    min(
                        OUTBOX_SECONDS,
                        next_poll - loop.time(),
                        self._paced or OUTBOX_SECONDS,
                    ),
                )
                woken = asyncio.create_task(self._woken.wait())
                try:
                    await asyncio.wait(
                        {stopped, woken},
                        timeout=wait,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    woken.cancel()
        finally:
            self._running = False
            stopped.cancel()
            cosmetics.cancel()
            for voice in self._voices.values():
                voice.cancel.set()  # kills a running transcription at once
            await asyncio.gather(
                cosmetics,
                *(voice.task for voice in self._voices.values()),
                return_exceptions=True,
            )
            if self._typing is not None:
                # One try, no 429 wait: shutdown must not sleep, and Linq drops
                # typing on its own after about 90 s.
                await send_cosmetic(
                    self._linq,
                    "typing_stop",
                    self._typing.chat,
                    self._counts,
                    retry=False,
                )
                self._typing = None
            self._linq.close()
            await self._admit_voices()
            self._linq = self._config = None
            self._state, self._reason = "disabled", None

    async def _call(self, method, *args):
        task = asyncio.create_task(asyncio.to_thread(method, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A request already on the wire may finish. Do not retry it or
            # start another, and join the bounded worker before returning.
            self._linq.close()
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _guard(self, step):
        try:
            await step()
        except Exception as exc:  # noqa: BLE001 - the loop must survive any failure
            _LOG.error("imessage step failed error=%s", type(exc).__name__)
            self._backoff("internal_error")

    # inbound

    async def poll(self) -> None:
        """One pass over every direct chat of the line and the allowed sender.
        A typing stop releases a held text after the first poll it wakes."""
        self._polls += 1
        number = self._polls
        try:
            await self._poll()
        finally:
            if self._release_after is not None and number >= self._release_after:
                self._release_after = self._sender_typing = self._sender_typing_chat = (
                    None
                )
                self.service.runner.wake.set()

    async def _poll(self) -> None:
        if self._retry_at and self._now() < self._retry_at:
            return
        await self._open()
        self._direct_chats = None
        try:
            records = await self._call(self._linq.list_chats)
        except LinqError as error:
            self._backoff(f"linq_{error.reason}")
            return
        chats = sorted(
            {
                chat
                for chat in (
                    direct_chat(r, self._config.line, self._config.allowlist)
                    for r in records
                )
                if chat
            }
        )
        self._direct_chats = self._typing_chats = frozenset(chats)
        problem = None
        for chat in chats:
            try:
                problem = await self._poll_chat(chat) or problem
            except _Halt as halt:
                problem = halt.reason
                if not halt.linq:
                    self._backoff(halt.reason)  # the engine: stop every chat
                    break
        else:
            try:
                problem = await self._read_hints() or problem
            except _Halt as halt:
                problem = halt.reason
                if not halt.linq:
                    self._backoff(halt.reason)
        await self._check_deliveries()
        if problem is None:
            self._ok()
        else:
            self._degrade(problem)
        _LOG.info(
            "imessage poll chats=%s state=%s reason=%s",
            len(chats),
            self._state,
            self._reason,
        )

    async def _poll_chat(self, chat):
        thread = self._digest("chat", chat)
        sync = await self._db(lambda db: _sync(db, thread, self._enabled_at), True)
        now = self._now()
        if sync["retry_at"] and now < datetime.fromisoformat(sync["retry_at"]):
            return "linq_backoff"
        floor = datetime.fromisoformat(sync["floor_at"])
        mark = sync["latest_created_at"]
        mark = (
            (min(now, datetime.fromisoformat(mark)), sync["latest_message_id"])
            if mark
            else None
        )
        since = max(floor, mark[0] if mark else floor) - POLL_OVERLAP
        try:
            read = await self._call(self._linq.list_messages, chat, since)
        except LinqError as error:
            await self._chat_backoff(thread)
            raise _Halt(f"linq_{error.reason}", linq=True) from None
        latest = mark
        try:
            for record in read.records:
                await self._decide(chat, thread, record, floor)
                created = parse_time(record.get("created_at"))
                if created is not None and created >= floor:
                    for tap in tapbacks(record, chat, self._config.allowlist):
                        await self._tapback(chat, tap)
                if created is not None:
                    key = (
                        min(now, created),
                        self._digest("message", str(record.get("id"))),
                    )
                    latest = key if latest is None else max(latest, key)
        except _Pending:
            pass
        except _Halt as halt:
            if halt.linq:
                await self._chat_backoff(thread)
            raise
        finally:
            await self._save_watermark(thread, latest)
        await self._db(
            lambda db: db.execute(
                """UPDATE imessage_sync SET last_success_at=?,retry_at=NULL,
                retry_delay_seconds=NULL WHERE external_thread=?""",
                (_iso(self._now()), thread),
            ),
            True,
        )
        if not read.complete:
            # The page cap ended the read before the watermark: older messages
            # in the gap are not replayed. Visible in status, once per pass.
            _LOG.warning("imessage poll gap records=%s", len(read.records))
            self._counts["gaps"] += 1
            return "poll_gap"
        return None

    async def _save_watermark(self, thread, latest):
        if latest is None:
            return
        await self._db(
            lambda db: db.execute(
                """UPDATE imessage_sync SET latest_created_at=?,latest_message_id=?
                WHERE external_thread=?""",
                (_iso(latest[0]), latest[1], thread),
            ),
            True,
        )

    async def _decide(self, chat, thread, record, floor):
        """Decide one record: ignore, notice, stop, or admit. Raises _Halt to retry."""
        message = inbound(record, chat, self._config.allowlist)
        if (
            message is None
            or message.created_at < floor
            or (message.sent_at is not None and message.sent_at < floor)
        ):
            return  # not from the sender, or before this enable
        digest = self._digest("message", message.message_id)
        if await self._decided(chat, digest):
            return
        kind = classify(message.text) if message.kind == "text" else message.kind
        stamp = _iso(message.created_at)
        if kind == "carrier_stop":
            # No turn and no reply. Linq enforces the opt-out too.
            await self._db(
                lambda db: db.execute(
                    """UPDATE imessage_sync SET latest_stop_at=? WHERE external_thread=?
                    AND (latest_stop_at IS NULL OR latest_stop_at<?)""",
                    (stamp, thread, stamp),
                ),
                True,
            )
            self._counts["carrier_stops"] += 1
            return
        # A later normal message ends a carrier opt-out.
        await self._db(
            lambda db: db.execute(
                """UPDATE imessage_sync SET latest_stop_at=NULL
                WHERE external_thread=? AND latest_stop_at<?""",
                (thread, stamp),
            ),
            True,
        )
        if kind == "empty":
            return
        if kind == "attachment_only":
            await self._notice(chat, digest, "attachment")
        elif kind == "conversational_stop":
            stopped = await self._stop(chat)
            await self._notice(chat, digest, "stop" if stopped else "nothing_running")
        elif utf16_units(message.text) > MAX_INBOUND_UNITS:
            await self._notice(chat, digest, "too_long")
        else:
            await self._admit(chat, digest, message)

    async def _decided(self, chat, digest) -> bool:
        """True when a notice already decided the message (sent again if lost)."""
        notice = await self._db(
            lambda db: db.execute(
                "SELECT kind,sent_at FROM imessage_notices WHERE external_message_id=?",
                (digest,),
            ).fetchone()
        )
        if (
            notice is not None
            and notice["sent_at"] is None
            and notice["kind"] != "limit"
        ):
            await self._send_notice(chat, digest, notice["kind"])
        return notice is not None

    async def _read_hints(self):
        """Read each message a reaction webhook named; a problem reason or None.

        The record comes from the API and must be in a verified direct chat.
        The webhook proves the tapback is new, so the enable floor does not
        apply. A message that is gone is dropped; after any other failed read
        the id waits for the next poll, and so do the ids after it."""
        while self._hints:
            message_id = next(iter(self._hints))
            del self._hints[message_id]
            try:
                record = await self._call(self._linq.get_message, message_id)
            except LinqError as error:
                if error.reason == "not_found":
                    _LOG.warning("imessage hint dropped reason=not_found")
                    continue
                _LOG.warning("imessage hint deferred reason=%s", error.reason)
                self._hint(message_id)
                return f"linq_{error.reason}"
            chat = record.get("chat_id")
            if chat not in self._direct_chats:
                continue
            try:
                for tap in tapbacks(record, chat, self._config.allowlist):
                    await self._tapback(chat, tap)
            except _Halt:
                self._hint(message_id)  # read it again next poll
                raise
        return None

    async def _tapback(self, chat, tap):
        """Admit the sender's tapback once, like a text, with host-written text.

        Like a text, it starts no turn while the chat is under a carrier opt-out.
        """
        digest = self._digest("tapback", tap.key)
        if await self._decided(chat, digest):
            return
        thread = self._digest("chat", chat)
        sync = await self._db(lambda db: _sync(db, thread, self._enabled_at), True)
        if sync["latest_stop_at"] is not None:
            return
        now = self._now()
        message = Inbound(
            f"{tapback.EVENT_PREFIX}{digest}",
            chat,
            tap.sender,
            now,
            None,
            tap.text(),
            "text",
        )
        await self._admit(chat, digest, message)

    async def _admit(self, chat, digest, message, closing=False):
        """Admit one message. `closing` (shutdown, Linq closed) sends nothing:
        no reply line, limit notice, or queued notice."""
        route = ("imessage", chat, message.message_id)
        thread = self.service.thread
        if await thread._db(lambda db: _receipt(db, route)):
            return  # decided in an earlier pass
        sender = sender_digest(message.sender, self._key)
        if not await self._db(lambda db: _admit(db, digest, sender, self._now()), True):
            self._counts["limited"] += 1
            if not closing:
                await self._limit_notice(chat, digest, sender)
            return
        text = message.text
        if message.media:
            lines = await self._media_lines(chat, digest, message)
            text = "\n".join([text or "(no text)", *lines])
        if (
            message.reply_to
            and not closing
            and (line := await self._reply_line(chat, message))
        ):
            text = f"{line}\n{text}"
        event = ChannelEvent(
            channel="imessage",
            external_thread=chat,
            external_message_id=message.message_id,
            sent_at=message.sent_at or message.created_at,
            text=text,
            presentation=PRESENTATION,
        )
        try:
            receipt = await self.service.enqueue(event)
        except Unavailable:
            raise _Halt("engine_unavailable") from None
        except ThreadInvariant:
            raise _Halt("admission_invalid") from None
        self._voices.pop(digest, None)
        if receipt.state != "accepted":
            _LOG.info("imessage refused by core reason=%s", receipt.reason)
            self._counts["refused"] += 1
            if not closing:
                await self._limit_notice(chat, digest, sender)
            return
        self._counts["accepted"] += 1
        if closing:
            return
        self._cosmetics.put(chat, "read")
        state = await thread.queue()
        waiting = next((i for i in state["queue"] if i["event_id"] == receipt.id), None)
        if (
            waiting
            and (waiting["position"] > 1 or state["active"] is not None)
            or (waiting is None and await thread.is_steer(receipt.id))
        ) and not await thread.will_join(receipt.id):
            await self._notice(chat, digest, "queued")

    async def _media_lines(self, chat, digest, message) -> list[str]:
        """Save or vault a message's media; one event line per part.

        Document MIME types stream in bounded memory directly to `documents`
        with a stable opaque external id and never write to the plaintext inbox.
        Non-document parts use `digest` to name their inbox directory, so a
        re-poll reuses saved files. A message with a voice note runs off the
        adapter loop, so replies, typing, and other chats go on: this raises
        _Pending until its task is done, and at most one such task runs."""
        items = message.media
        if not any((m.mime_type or "").startswith("audio/") for m in items):
            cancel = inbox.Cancel()
            return await self._blocking_cancellable(
                cancel,
                inbox.save,
                items,
                digest,
                opener=self._media_opener,
                documents=self._documents_client,
                cancel=cancel,
            )
        if (voice := self._voices.get(digest)) is not None:
            if not voice.task.done():
                raise _Pending
            try:
                return voice.task.result()  # `_admit` drops it once enqueued
            except BaseException:
                del self._voices[digest]  # the next poll starts it again
                raise
        if any(not voice.task.done() for voice in self._voices.values()):
            raise _Pending  # one voice note at a time
        cancel = inbox.Cancel()
        task = asyncio.create_task(
            self._blocking_cancellable(
                cancel,
                inbox.save,
                items,
                digest,
                opener=self._media_opener,
                documents=self._documents_client,
                transcribe=lambda path: self._transcriber.transcribe(
                    path, cancel.event
                ),
                cancel=cancel,
            )
        )
        task.add_done_callback(lambda _: self.wake())
        self._voices[digest] = _Voice(task, cancel, chat, message)
        raise _Pending

    async def _admit_voices(self) -> None:
        """At shutdown, admit each voice note not yet admitted, with the lines it
        has (a killed transcription says `transcript unavailable`): the next
        start's floor is past it, so it would be lost. Linq is closed by now,
        so nothing is sent; a failed admission is logged."""
        for digest, voice in list(self._voices.items()):
            try:
                await self._admit(voice.chat, digest, voice.message, closing=True)
            except Exception as exc:  # noqa: BLE001 - shutdown goes on
                _LOG.warning(
                    "imessage voice note not admitted at shutdown error=%s",
                    type(exc).__name__,
                )
        self._voices.clear()

    async def _reply_line(self, chat, message) -> str | None:
        """The context line for a reply, read from Linq by id (GET only); None
        when the target cannot be read or is not a message of this chat."""
        try:
            record = await self._call(self._linq.get_message, message.reply_to)
        except (LinqError, ValueError) as error:
            _LOG.info(
                "imessage reply target unresolved reason=%s",
                getattr(error, "reason", "invalid"),
            )
            return None
        return reply_context(record, chat)

    async def _stop(self, chat) -> bool:
        """Atomically stop this chat's events, including hidden steering sources."""
        result = await self.service.stop_chat(chat)
        return bool(result.cancelled_queued or result.stopped_heads)

    # notices and outbound

    async def _limit_notice(self, chat, digest, sender):
        if await self._db(
            lambda db: _reserve_limit_notice(db, digest, sender, self._now()), True
        ):
            await self._send_notice(chat, digest, "limit")

    async def _notice(self, chat, digest, kind):
        await self._db(
            lambda db: db.execute(
                "INSERT OR IGNORE INTO imessage_notices VALUES (?,?,NULL)",
                (digest, kind),
            ),
            True,
        )
        await self._send_notice(chat, digest, kind)

    async def _send_notice(self, chat, digest, kind):
        text = NOTICES.get(kind)
        if text is not None:
            key = idempotency_key(f"notice-{digest}", 0)
            if isinstance(failed := await self._send(chat, text, key), LinqError):
                raise _Halt(f"linq_{failed.reason}", linq=True)
            self._counts[f"notice_{kind}"] += 1
        await self._db(
            lambda db: db.execute(
                "UPDATE imessage_notices SET sent_at=? WHERE external_message_id=?",
                (_iso(self._now()), digest),
            ),
            True,
        )

    async def _post_text(self, chat, text, key, reply_to=None) -> str:
        """POST one text and return its Linq message id. A text that is one
        public https link goes as a link part (a rich preview); if Linq refuses
        that part, the same text goes once as a text part under a key derived
        from `key`, so a retry after a restart stays one text. `reply_to` sends
        it as a reply to that Linq message (threaded)."""
        if (url := preview_link(text)) is None:
            return await self._call(self._linq.send_text, chat, text, key, reply_to)
        try:
            return await self._call(self._linq.send_link, chat, url, key, reply_to)
        except LinqError as error:
            if error.reason != "rejected":
                raise
            _LOG.info("imessage link part refused code=%s", error.code)
            self._counts["link_refused"] += 1
            return await self._call(
                self._linq.send_text, chat, text, f"{key}-text", reply_to
            )

    async def _send(self, chat, text, key, reply_to=None) -> str | LinqError | None:
        """Send one text; return its Linq message id, a retryable failure, or
        None when it was dropped.

        An undeliverable text counts as done (dropped) so it cannot block the
        channel."""
        try:
            sent = await self._post_text(chat, text, key, reply_to)
            self._sent_at[chat] = self._now()
            return sent
        except LinqError as error:
            if error.reason in UNDELIVERABLE:
                _LOG.warning("imessage text dropped reason=%s", error.reason)
                self._counts["dropped"] += 1
                return None
            self._degrade(f"linq_{error.reason}")
            return error
        except ValueError:
            _LOG.warning("imessage text dropped reason=invalid")
            self._counts["dropped"] += 1
        return None

    async def drain(self) -> None:
        """Text every unacknowledged outbound row, oldest first, paced per chat.

        A row is one or more texts (`chunks`), each with a stable idempotency
        key; the count Linq accepted is stored, so a restart or a lost ack goes
        on with the next text and makes no second one. The ack follows only
        after every text is accepted. A text that must wait for its pace ends
        the drain and sets `_paced`.
        """
        self._paced = None
        if self._retry_at and self._now() < self._retry_at:
            return
        if self._direct_chats is None:
            return  # a fresh discovery must succeed before sending
        await self._sweep_attachments()
        if not await self._retries():
            return
        thread = self.service.thread
        done = set()  # a row whose ack did not hold waits for the next drain
        while (
            out := await self._addressed(await thread.next_outbound("imessage"))
        ) is not None:
            if out.id in done:
                return
            done.add(out.id)
            if out.release_id is not None:
                if await self.send_reply(out) == "wait":
                    return
                continue
            digest = self._digest("chat", out.external_thread)
            sync = await self._db(
                lambda db, chat=digest: _sync(db, chat, self._enabled_at), True
            )
            if sync["retry_at"] and self._now() < datetime.fromisoformat(
                sync["retry_at"]
            ):
                return
            if out.external_thread not in self._direct_chats:
                _LOG.warning("imessage reply dropped reason=unverified_chat")
                self._counts["dropped"] += 1
                outcome = "dropped"
            elif sync["latest_stop_at"] is None:
                send = (
                    self._react
                    if out.reaction
                    else self._media
                    if out.media
                    else self._text
                )
                if (outcome := await send(out, digest)) is None:
                    return
                if outcome == "sent":
                    self._counts["outbound_sent"] += 1
                # "noted": `_text` noted a refused text before its progress,
                # the one note that holds across a restart.
            else:
                _LOG.info("imessage reply dropped reason=carrier_opt_out")
                self._counts["dropped"] += 1
                outcome = "dropped"
            if outcome == "dropped":
                await self._note(out)  # before the ack: a lost ack notes it once
            if not await thread.ack_outbound("imessage", out.id):
                continue
            progress = self._digest("outbound", out.id)
            self._uploads.pop(out.id, None)

            def forget(db, row=progress):
                later = _iso(self._now() + DELETE_AFTER_SEND)
                db.execute("DELETE FROM imessage_progress WHERE outbound=?", (row,))
                # An attachment of a row that ended unsent goes to the trash
                # too; a sent one is there already with its own time.
                db.execute(
                    """INSERT OR IGNORE INTO imessage_attachment_trash
                    SELECT attachment_id,? FROM imessage_media
                    WHERE outbound=? AND attachment_id IS NOT NULL""",
                    (later, row),
                )
                db.execute("DELETE FROM imessage_media WHERE outbound=?", (row,))

            await self._db(forget, True)

    async def _addressed(self, out):
        """A `message` row has no chat: it goes to the one verified direct
        chat. With several, it goes to the chat of the newest text event when
        that chat is one of them. Otherwise it keeps no chat and the drain
        drops it as unverified. The model never selects the chat."""
        if out is None or out.external_thread is not None:
            return out
        chats = self._direct_chats or frozenset()
        chat = next(iter(chats)) if len(chats) == 1 else ""
        if len(chats) > 1:
            latest = await self.service.thread.latest_text_chat()
            chat = latest if latest in chats else ""
        return replace(out, external_thread=chat)

    def _parts_of(self, out) -> list[str]:
        """The row's texts, as `chunks` splits them for its presentation."""
        size = out.presentation.max_chunk_chars or CHUNK_UNITS
        split = (out.id, out.presentation.format, size)
        if self._parts is None or self._parts[0] != split:
            text = (
                plain(out.payload)
                if out.presentation.format == "plain_text"
                else out.payload
            )
            self._parts = (split, chunks(text, size))
        return self._parts[1]

    async def _text(self, out, digest) -> str | None:
        """Send the row's texts Linq has not accepted yet, in order and paced.

        "sent" once all are accepted, "noted" when Linq refused any for good
        (noted before its progress is stored, so a restart that finds every
        part done made the note already), None while one must wait."""
        parts = self._parts_of(out)
        progress = self._digest("outbound", out.id)
        row = await self._db(
            lambda db: db.execute(
                "SELECT sent_parts FROM imessage_progress WHERE outbound=?",
                (progress,),
            ).fetchone()
        )
        dropped = False
        for index in range(row[0] if row else 0, len(parts)):
            spacing = (
                SEND_SPACING_SECONDS
                if index < RUNAWAY_PARTS
                else RUNAWAY_SPACING_SECONDS
            )
            if self._wait_pace(out.external_thread, spacing):
                return None
            key = idempotency_key(out.id, index)
            sent = await self._send(
                out.external_thread, parts[index], key, _reply_to(out)
            )
            if isinstance(sent, LinqError):
                limited = sent.reason == "rate_limited" and sent.retry_after
                await self._chat_backoff(digest, limited or 0)
                return None
            if sent is None:
                dropped = True
                await self._note(out)  # before its progress: a restart notes once

            def store(db, part=index, sent=sent):
                db.execute(
                    """INSERT INTO imessage_progress VALUES (?,?) ON CONFLICT(outbound)
                    DO UPDATE SET sent_parts=max(sent_parts,excluded.sent_parts)""",
                    (progress, part + 1),
                )
                if sent is not None:
                    _track(db, out.id, part, sent, None, self._now())

            await self._db(store, True)
        return "noted" if dropped else "sent"

    async def _react(self, out, digest) -> str | None:
        """Send the row's tapback to the text that started its event, paced:
        "sent", "dropped", or None while it must wait. The accept is stored, so
        a restart before the ack sends nothing again."""
        progress = self._digest("outbound", out.id)
        if await self._db(
            lambda db: db.execute(
                "SELECT 1 FROM imessage_progress WHERE outbound=?", (progress,)
            ).fetchone()
        ):
            return "sent"
        if not _is_uuid(out.reply_to):
            # The event did not start with a text (a tapback event).
            _LOG.warning("imessage tapback dropped reason=no_message")
            self._counts["dropped"] += 1
            return "dropped"
        if self._wait_pace(out.external_thread, SEND_SPACING_SECONDS):
            return None
        try:
            await self._call(self._linq.react, out.reply_to, out.reaction)
        except LinqError as error:
            if error.reason in UNDELIVERABLE:
                _LOG.warning("imessage tapback dropped reason=%s", error.reason)
                self._counts["dropped"] += 1
                return "dropped"
            self._degrade(f"linq_{error.reason}")
            limited = error.reason == "rate_limited" and error.retry_after
            await self._chat_backoff(digest, limited or 0)
            return None
        except ValueError:
            _LOG.warning("imessage tapback dropped reason=invalid")
            self._counts["dropped"] += 1
            return "dropped"
        self._sent_at[out.external_thread] = self._now()
        await self._db(
            lambda db: db.execute(
                "INSERT OR IGNORE INTO imessage_progress VALUES (?,1)", (progress,)
            ),
            True,
        )
        return "sent"

    async def _media(self, out, digest) -> str | None:
        """Send the row's file by Linq pre-upload: "sent", "dropped", or None
        while it must wait.

        Create the attachment, PUT its bytes, then send it with the row's
        idempotency key. The phase is stored after each step, so a restart
        after the upload sends without uploading again. A created upload that
        expired, or one this process no longer holds, is created again (the
        unsent attachment is deleted). DELETE_AFTER_SEND after the send, the
        attachment is deleted from Linq. A file Linq refuses, a trashed
        artifact, or a file that failed MEDIA_ATTEMPTS times is dropped so it
        cannot block the outbox.
        """
        progress = self._digest("outbound", out.id)
        row = await self._db(
            lambda db: db.execute(
                "SELECT attachment_id,phase,failures FROM imessage_media WHERE outbound=?",
                (progress,),
            ).fetchone()
        )
        attachment, phase, failures = tuple(row) if row else (None, None, 0)
        held = self._uploads.get(out.id)
        if phase in (None, "created") and (
            held is None or self._now() >= held[0].expires_at - UPLOAD_MARGIN
        ):
            phase = "create"
        step = {
            "create": self._ensure_upload,
            "created": self._put,
            "uploaded": self._send_media,
            "sent": self._was_sent,  # its ack did not hold: ack it again
        }[phase]
        try:
            return await step(out, progress, attachment)
        except LinqError as error:
            failed = error
        except OSError, HTTPException:  # the artifact could not be read
            failed = None
        if failed is not None and failed.reason in UNDELIVERABLE:
            return self._drop_media(failed.reason)
        if failures + 1 >= MEDIA_ATTEMPTS:
            return self._drop_media("failed_attempts")
        await self._db(
            lambda db: db.execute(
                """INSERT INTO imessage_media(outbound,failures) VALUES (?,1)
                ON CONFLICT(outbound) DO UPDATE SET failures=failures+1""",
                (progress,),
            ),
            True,
        )
        if failed is not None:
            self._degrade(f"linq_{failed.reason}")
        limited = failed is not None and failed.reason == "rate_limited"
        await self._chat_backoff(digest, (limited and failed.retry_after) or 0)
        return None

    async def _was_sent(self, out, progress, attachment) -> str:
        return "sent"

    async def _store_media(self, progress, attachment, phase):
        await self._db(
            lambda db: db.execute(
                """INSERT INTO imessage_media(outbound,attachment_id,phase)
                VALUES (?,?,?) ON CONFLICT(outbound)
                DO UPDATE SET attachment_id=excluded.attachment_id,phase=excluded.phase""",
                (progress, attachment, phase),
            ),
            True,
        )

    async def _ensure_upload(self, out, progress, attachment) -> str | None:
        """Create the attachment (again, deleting an unsent one), then PUT it."""
        if attachment:
            await self._drop_attachment(attachment)
        data = await asyncio.to_thread(media.content, out.media.artifact_id)
        if data is None:
            return self._drop_media("artifact_gone")
        name = media.outbound_name(out.media.name)
        upload = await self._call(
            self._linq.create_attachment, name, out.media.mime, len(data)
        )
        self._uploads[out.id] = (upload, data)
        await self._store_media(progress, upload.attachment_id, "created")
        return await self._put(out, progress, upload.attachment_id)

    async def _put(self, out, progress, attachment) -> str | None:
        """PUT the held bytes to the presigned URL, then send."""
        try:
            await self._call(self._linq.upload_attachment, *self._uploads[out.id])
        except LinqError as error:
            if error.status == 403:  # the presigned URL expired or broke
                self._uploads.pop(out.id, None)
            raise
        self._uploads.pop(out.id, None)
        await self._store_media(progress, attachment, "uploaded")
        return await self._send_media(out, progress, attachment)

    async def _send_media(self, out, progress, attachment) -> str | None:
        """Send the uploaded attachment, paced; trash it for DELETE_AFTER_SEND."""
        if self._wait_pace(out.external_thread, SEND_SPACING_SECONDS):
            return None
        key = idempotency_key(out.id, 0)
        message = await self._call(
            self._linq.send_media, out.external_thread, attachment, key, _reply_to(out)
        )
        self._sent_at[out.external_thread] = self._now()

        def sent(db):
            db.execute(
                "UPDATE imessage_media SET phase='sent' WHERE outbound=?", (progress,)
            )
            db.execute(
                "INSERT OR IGNORE INTO imessage_attachment_trash VALUES (?,?)",
                (attachment, _iso(self._now() + DELETE_AFTER_SEND)),
            )
            _track(db, out.id, 0, message, attachment, self._now())

        await self._db(sent, True)
        return "sent"

    def _wait_pace(self, chat, spacing) -> bool:
        """True (and `_paced` set) while the chat's last text is under `spacing` old."""
        last = self._sent_at.get(chat)
        if last and (wait := (last - self._now()).total_seconds() + spacing) > 0:
            self._paced = wait
            return True
        return False

    async def _sweep_attachments(self) -> None:
        """Delete sent attachments from Linq once DELETE_AFTER_SEND passed."""
        due = await self._db(
            lambda db: [
                row[0]
                for row in db.execute(
                    """SELECT attachment_id FROM imessage_attachment_trash
                    WHERE delete_after<=? ORDER BY delete_after LIMIT 4""",
                    (_iso(self._now()),),
                )
            ]
        )
        for attachment in due:
            # A failed delete is tried again DELETE_AFTER_SEND later.
            later = None if await self._drop_attachment(attachment) else self._now()
            await self._db(
                lambda db, row=attachment, later=later: (
                    db.execute(
                        "DELETE FROM imessage_attachment_trash WHERE attachment_id=?",
                        (row,),
                    )
                    if later is None
                    else db.execute(
                        """UPDATE imessage_attachment_trash SET delete_after=?
                    WHERE attachment_id=?""",
                        (_iso(later + DELETE_AFTER_SEND), row),
                    )
                ),
                True,
            )

    async def _drop_attachment(self, attachment) -> bool:
        """Delete a Linq attachment; a failure is logged and returns False."""
        try:
            await self._call(self._linq.delete_attachment, attachment)
            return True
        except LinqError as error:
            _LOG.warning("imessage attachment delete failed reason=%s", error.reason)
            self._counts["media_delete_failed"] += 1
            return False

    def _drop_media(self, reason) -> str:
        _LOG.warning("imessage media dropped reason=%s", reason)
        self._counts["dropped"] += 1
        return "dropped"

    # Coalesced multipart reply release workflow (NM-283).

    async def send_reply(
        self, out, media_items=None
    ) -> Literal["sent", "wait", "dropped"]:
        """Deliver one coalesced reply release with durable per-medium upload
        progress, one idempotent multipart POST, and atomic terminal ack."""
        if self._retry_at and self._now() < self._retry_at:
            return "wait"
        if self._direct_chats is None:
            return "wait"
        release_id = out.release_id or out.id
        if not isinstance(release_id, str) or not release_id:
            raise ValueError("release id required")
        items = tuple(out.release_media if media_items is None else media_items)
        out = await self._addressed(out)
        digest = self._digest("chat", out.external_thread)
        sync = await self._db(
            lambda db, chat=digest: _sync(db, chat, self._enabled_at), True
        )
        if sync["retry_at"] and self._now() < datetime.fromisoformat(sync["retry_at"]):
            return "wait"
        if out.external_thread not in self._direct_chats:
            _LOG.warning("imessage reply dropped reason=unverified_chat")
            self._counts["dropped"] += 1
            return await self._drop_whole_release(out, release_id)
        if sync["latest_stop_at"] is not None:
            _LOG.info("imessage reply dropped reason=carrier_opt_out")
            self._counts["dropped"] += 1
            return await self._drop_whole_release(out, release_id)

        await self._init_release_media(release_id, items)
        for item in items:
            if (
                await self._advance_release_medium(out, release_id, item, digest)
                == "wait"
            ):
                return "wait"

        uploaded_ids = await self._release_uploaded_ids(release_id, items)
        if self._wait_pace(out.external_thread, SEND_SPACING_SECONDS):
            return "wait"
        key = release_idempotency_key(release_id)
        target_reply = _reply_to(out)
        try:
            sent_msg_id = await self._call(
                self._linq.send_multipart,
                out.external_thread,
                out.payload,
                uploaded_ids,
                key,
                target_reply,
            )
        except LinqError as error:
            if error.reason in UNDELIVERABLE:
                _LOG.warning("imessage reply dropped reason=%s", error.reason)
                self._counts["dropped"] += 1
                return await self._drop_whole_release(out, release_id)
            self._degrade(f"linq_{error.reason}")
            limited = error.reason == "rate_limited" and error.retry_after
            await self._chat_backoff(digest, limited or 0)
            return "wait"
        except ValueError:
            _LOG.warning("imessage reply dropped reason=invalid")
            self._counts["dropped"] += 1
            return await self._drop_whole_release(out, release_id)

        self._sent_at[out.external_thread] = self._now()
        self._counts["outbound_sent"] += 1
        delete_after = _iso(self._now() + DELETE_AFTER_SEND)
        tracked_attachments = ",".join(uploaded_ids) or None

        def record_sent(db):
            for attachment_id in uploaded_ids:
                db.execute(
                    "INSERT OR IGNORE INTO imessage_attachment_trash VALUES (?,?)",
                    (attachment_id, delete_after),
                )
            _track(db, release_id, 0, sent_msg_id, tracked_attachments, self._now())

        await self._db(record_sent, True)
        await self.service.thread.ack_reply_release(release_id, outcome="sent")
        await self._cleanup_release_media(release_id)
        return "sent"

    async def _init_release_media(self, release_id: str, items) -> None:
        if not items:
            return
        stamp = _iso(self._now())

        def write(db):
            for item in items:
                db.execute(
                    """INSERT OR IGNORE INTO imessage_release_media
                    (release_id,message_media_id,phase,updated_at)
                    VALUES (?,?,'pending',?)""",
                    (release_id, item.id, stamp),
                )

        await self._db(write, True)

    async def _advance_release_medium(
        self, out, release_id: str, item, digest: str
    ) -> Literal["ready", "wait"]:
        row = await self._db(
            lambda db: db.execute(
                """SELECT attachment_id,phase,failures
                FROM imessage_release_media
                WHERE release_id=? AND message_media_id=?""",
                (release_id, item.id),
            ).fetchone()
        )
        attachment_id, phase, failures = tuple(row)
        if phase in ("uploaded", "dropped"):
            return "ready"
        cache_key = (release_id, item.id)
        if phase == "created":
            held = self._release_uploads.get(cache_key)
            if held is None or self._now() >= held[0].expires_at - UPLOAD_MARGIN:
                self._release_uploads.pop(cache_key, None)
                stamp = _iso(self._now())

                def reset(db, old_attachment=attachment_id):
                    if old_attachment is not None:
                        db.execute(
                            "INSERT OR IGNORE INTO imessage_attachment_trash VALUES (?,?)",
                            (old_attachment, stamp),
                        )
                    db.execute(
                        """UPDATE imessage_release_media
                        SET attachment_id=NULL,phase='pending',created_at=NULL,updated_at=?
                        WHERE release_id=? AND message_media_id=?""",
                        (stamp, release_id, item.id),
                    )

                await self._db(reset, True)
                attachment_id, phase = None, "pending"

        if phase == "pending":
            try:
                data = await asyncio.to_thread(media.content, item.artifact_id)
            except OSError, HTTPException:
                return await self._retry_or_drop_release_medium(
                    out, release_id, item.id, failures, digest, None
                )
            if data is None:
                await self._drop_release_medium(
                    out, release_id, item.id, "artifact_gone", None
                )
                return "ready"
            try:
                name = media.outbound_name(item.name)
                upload = await self._call(
                    self._linq.create_attachment, name, item.mime, len(data)
                )
            except ValueError:
                await self._drop_release_medium(
                    out, release_id, item.id, "invalid_media", None
                )
                return "ready"
            except LinqError as error:
                if error.reason in UNDELIVERABLE:
                    await self._drop_release_medium(
                        out, release_id, item.id, error.reason, None
                    )
                    return "ready"
                return await self._retry_or_drop_release_medium(
                    out, release_id, item.id, failures, digest, error
                )
            stamp = _iso(self._now())
            self._release_uploads[cache_key] = (upload, data)
            await self._db(
                lambda db: db.execute(
                    """UPDATE imessage_release_media
                    SET attachment_id=?,phase='created',created_at=?,updated_at=?
                    WHERE release_id=? AND message_media_id=?""",
                    (upload.attachment_id, stamp, stamp, release_id, item.id),
                ),
                True,
            )
            attachment_id, phase = upload.attachment_id, "created"

        if phase == "created":
            upload, data = self._release_uploads[cache_key]
            try:
                await self._call(self._linq.upload_attachment, upload, data)
            except LinqError as error:
                if error.status == 403:
                    self._release_uploads.pop(cache_key, None)
                if error.reason in UNDELIVERABLE:
                    self._release_uploads.pop(cache_key, None)
                    await self._drop_release_medium(
                        out, release_id, item.id, error.reason, attachment_id
                    )
                    return "ready"
                return await self._retry_or_drop_release_medium(
                    out,
                    release_id,
                    item.id,
                    failures,
                    digest,
                    error,
                    attachment_id=attachment_id,
                )
            self._release_uploads.pop(cache_key, None)
            stamp = _iso(self._now())
            await self._db(
                lambda db: db.execute(
                    """UPDATE imessage_release_media
                    SET phase='uploaded',uploaded_at=?,updated_at=?
                    WHERE release_id=? AND message_media_id=?""",
                    (stamp, stamp, release_id, item.id),
                ),
                True,
            )
        return "ready"

    async def _retry_or_drop_release_medium(
        self,
        out,
        release_id: str,
        media_id: str,
        failures: int,
        digest: str,
        error: LinqError | None,
        *,
        attachment_id: str | None = None,
    ) -> Literal["ready", "wait"]:
        if failures + 1 >= MEDIA_ATTEMPTS:
            self._release_uploads.pop((release_id, media_id), None)
            await self._drop_release_medium(
                out,
                release_id,
                media_id,
                "failed_attempts",
                attachment_id,
                increment_failures=True,
            )
            return "ready"
        stamp = _iso(self._now())
        await self._db(
            lambda db: db.execute(
                """UPDATE imessage_release_media
                SET failures=failures+1,updated_at=?
                WHERE release_id=? AND message_media_id=?""",
                (stamp, release_id, media_id),
            ),
            True,
        )
        if error is not None:
            self._degrade(f"linq_{error.reason}")
        limited = error is not None and error.reason == "rate_limited"
        await self._chat_backoff(digest, (limited and error.retry_after) or 0)
        return "wait"

    async def _drop_release_medium(
        self,
        out,
        release_id: str,
        media_id: str,
        reason: str,
        attachment_id: str | None,
        *,
        increment_failures: bool = False,
    ) -> None:
        stamp = _iso(self._now())

        def write(db):
            if attachment_id is not None:
                db.execute(
                    "INSERT OR IGNORE INTO imessage_attachment_trash VALUES (?,?)",
                    (attachment_id, stamp),
                )
            inc = ",failures=failures+1" if increment_failures else ""
            db.execute(
                f"""UPDATE imessage_release_media
                SET phase='dropped',terminal_reason=?,dropped_at=coalesce(dropped_at,?),
                    updated_at=?{inc}
                WHERE release_id=? AND message_media_id=?""",
                (reason, stamp, stamp, release_id, media_id),
            )

        await self._db(write, True)
        _LOG.warning("imessage media dropped reason=%s", reason)
        self._counts["dropped"] += 1
        await self._note(out)

    async def _release_uploaded_ids(self, release_id: str, items) -> tuple[str, ...]:
        if not items:
            return ()
        rows_map = await self._db(
            lambda db: {
                row["message_media_id"]: (row["phase"], row["attachment_id"])
                for row in db.execute(
                    """SELECT message_media_id,phase,attachment_id
                    FROM imessage_release_media WHERE release_id=?""",
                    (release_id,),
                )
            }
        )
        uploaded: list[str] = []
        for item in items:
            phase, attachment_id = rows_map[item.id]
            if phase == "uploaded" and attachment_id is not None:
                uploaded.append(attachment_id)
        return tuple(uploaded)

    async def _drop_whole_release(self, out, release_id: str) -> Literal["dropped"]:
        await self._note(out)
        delete_after = _iso(self._now() + DELETE_AFTER_SEND)
        await self._db(
            lambda db: db.execute(
                """INSERT OR IGNORE INTO imessage_attachment_trash
                SELECT attachment_id,? FROM imessage_release_media
                WHERE release_id=? AND attachment_id IS NOT NULL""",
                (delete_after, release_id),
            ),
            True,
        )
        await self.service.thread.ack_reply_release(release_id, outcome="dropped")
        await self._cleanup_release_media(release_id)
        return "dropped"

    async def _cleanup_release_media(self, release_id: str) -> None:
        for cache_key in [k for k in self._release_uploads if k[0] == release_id]:
            self._release_uploads.pop(cache_key, None)
        await self._db(
            lambda db: db.execute(
                "DELETE FROM imessage_release_media WHERE release_id=?",
                (release_id,),
            ),
            True,
        )

    # delivery status: one retry, then a host notice

    async def _check_deliveries(self) -> None:
        """GET the status of recently sent parts, at most STATUS_CHECKS per pass.

        Delivered parts and parts past DELIVERY_WINDOW are done. A failed part
        reserves its one retry (`drain` sends it); a failed retry is noted. A
        check error for one part ends the pass unless it is that part's own
        (CHECK_GONE): then the part waits its recheck and the pass goes on."""
        now = self._now()
        floor = now if self._failed_wake else now - STATUS_RECHECK
        self._failed_wake = False

        def due(db):
            db.execute(
                """DELETE FROM imessage_delivery
                WHERE message_id IS NOT NULL AND sent_at<?""",
                (_iso(now - DELIVERY_WINDOW),),
            )
            return db.execute(
                """SELECT outbound,part,message_id,attempt FROM imessage_delivery
                WHERE message_id IS NOT NULL AND coalesce(checked_at,'')<=?
                ORDER BY coalesce(checked_at,''),sent_at LIMIT ?""",
                (_iso(floor), STATUS_CHECKS),
            ).fetchall()

        where = "outbound=? AND part=? AND message_id=?"
        for outbound, part, message, attempt in await self._db(due, True):
            row = (outbound, part, message)
            try:
                status = await self._call(self._linq.delivery_status, message)
            except (LinqError, ValueError) as error:
                reason = getattr(error, "reason", "invalid")
                _LOG.warning("imessage delivery check failed reason=%s", reason)
                self._counts["delivery_check_failed"] += 1
                if reason not in CHECK_GONE:
                    return  # the next pass checks again
                status = None
            else:
                self._counts["delivery_checked"] += 1
            if status in DELIVERED:
                await self._db(
                    lambda db, row=row: db.execute(
                        f"DELETE FROM imessage_delivery WHERE {where}", row
                    ),
                    True,
                )
            elif status != "failed":
                await self._db(
                    lambda db, row=row: db.execute(
                        f"UPDATE imessage_delivery SET checked_at=? WHERE {where}",
                        (_iso(self._now()), *row),
                    ),
                    True,
                )
            else:
                _LOG.warning("imessage delivery failed attempt=%s", attempt)
                self._counts["delivery_failed"] += 1
                if attempt:
                    await self._give_up(outbound, part)
                    continue
                # Reserve the one retry before it is sent: a restart sends it
                # with the same key, never a second time.
                await self._db(
                    lambda db, row=row: db.execute(
                        f"""UPDATE imessage_delivery SET message_id=NULL,attempt=1,
                        checked_at=NULL WHERE {where}""",
                        row,
                    ),
                    True,
                )

    async def _retries(self) -> bool:
        """Send each reserved retry once, paced; false when one must wait."""
        due = await self._db(
            lambda db: db.execute(
                """SELECT outbound,part,attachment_id,sent_at FROM imessage_delivery
                WHERE message_id IS NULL ORDER BY sent_at LIMIT ?""",
                (STATUS_CHECKS,),
            ).fetchall()
        )
        for outbound, part, attachment, sent_at in due:
            out = await self._addressed(
                await self.service.thread.outbound("imessage", outbound)
            )
            plan = await self._retry_plan(out, sent_at, attachment)
            if plan == "wait":
                return False
            if plan == "give_up":
                await self._give_up(outbound, part)
                continue
            if self._wait_pace(out.external_thread, SEND_SPACING_SECONDS):
                return False
            chat = self._digest("chat", out.external_thread)
            if (sent := await self._resend(out, part, attachment, chat)) is None:
                return False
            self._counts["delivery_retried"] += 1
            if sent is False:
                await self._give_up(outbound, part)
                continue

            def track(db, out=out, part=part, sent=sent, attachment=attachment):
                db.execute(
                    """UPDATE imessage_delivery SET message_id=?,sent_at=?,checked_at=NULL
                    WHERE outbound=? AND part=?""",
                    (sent, _iso(self._now()), out.id, part),
                )
                if attachment is not None:  # held for its own DELETE_AFTER_SEND
                    later = _iso(self._now() + DELETE_AFTER_SEND)
                    for aid in (a for a in attachment.split(",") if a):
                        db.execute(
                            "UPDATE imessage_attachment_trash SET delete_after=? WHERE attachment_id=?",
                            (later, aid),
                        )

            await self._db(track, True)
        return True

    async def _retry_plan(self, out, sent_at, attachment) -> str:
        """Plan one reserved retry: "send", "wait" for a chat backoff, or "give_up"."""
        if (
            out is None
            or self._now() >= datetime.fromisoformat(sent_at) + DELIVERY_WINDOW
            or out.external_thread not in self._direct_chats
        ):
            return "give_up"
        chat = self._digest("chat", out.external_thread)
        sync = await self._db(lambda db: _sync(db, chat, self._enabled_at), True)
        if sync["retry_at"] and self._now() < datetime.fromisoformat(sync["retry_at"]):
            return "wait"
        if sync["latest_stop_at"] is not None:
            return "give_up"
        if attachment is None:
            return "send"
        att_ids = [a for a in attachment.split(",") if a]
        if not att_ids:
            return "send"
        # Files are sent again only while Linq still holds every uploaded attachment.
        held = await self._db(
            lambda db: (
                db.execute(
                    f"SELECT count(*) FROM imessage_attachment_trash WHERE attachment_id IN ({','.join('?' * len(att_ids))})",
                    att_ids,
                ).fetchone()[0]
                == len(att_ids)
            )
        )
        return "send" if held else "give_up"

    async def _resend(self, out, part, attachment, chat) -> str | bool | None:
        """Send one part again with its retry key: the new Linq message id, False
        when Linq refuses it for good, None to wait."""
        key = idempotency_key(f"retry-{out.id}", part)
        try:
            if out.release_id is not None:
                att_ids = tuple(a for a in (attachment or "").split(",") if a)
                sent = await self._call(
                    self._linq.send_multipart,
                    out.external_thread,
                    out.payload,
                    att_ids,
                    key,
                    _reply_to(out),
                )
            elif attachment is not None:
                sent = await self._call(
                    self._linq.send_media,
                    out.external_thread,
                    attachment,
                    key,
                    _reply_to(out),
                )
            else:
                parts = self._parts_of(out)
                if part >= len(parts):
                    return False
                sent = await self._post_text(
                    out.external_thread, parts[part], key, _reply_to(out)
                )
        except LinqError as error:
            if error.reason in UNDELIVERABLE:
                return False
            self._degrade(f"linq_{error.reason}")
            limited = error.reason == "rate_limited" and error.retry_after
            await self._chat_backoff(chat, limited or 0)
            return None
        except ValueError:
            return False
        self._sent_at[out.external_thread] = self._now()
        return sent

    async def _give_up(self, outbound, part) -> None:
        """Stop tracking a part that will not arrive and note its reply once."""
        out = await self.service.thread.outbound("imessage", outbound)
        if out is not None:
            await self._note(out)
        await self._db(
            lambda db: db.execute(
                "DELETE FROM imessage_delivery WHERE outbound=? AND part=?",
                (outbound, part),
            ),
            True,
        )

    async def _note(self, out) -> None:
        """One host notice on the web transcript for a reply that did not arrive."""
        preview = " ".join(out.payload.split())
        if len(preview) > NOTICE_PREVIEW:
            preview = preview[: NOTICE_PREVIEW - 1] + "…"
        id = hashlib.sha256(f"imessage-delivery-failed:{out.id}".encode()).hexdigest()
        if await self.service.note(id[:32], DELIVERY_NOTICE.format(preview)):
            _LOG.warning("imessage delivery noted")
            self._counts["delivery_noted"] += 1

    async def typing(self) -> None:
        """Show typing while a text turn is active (not while it only waits).

        Start it when the turn becomes active; start it again every TYPING_REFRESH,
        and after a text of the turn went out (a sent text clears it). Stop it when the turn ends without a
        text since the last start, or was stopped."""
        if self._cosmetics is None or self._direct_chats is None:
            return
        thread = self.service.thread
        view = await thread._db(_typing_view)
        shown = self._typing
        if shown is not None and (view is None or view[0] != shown.event):
            seq, stopped = await thread._db(lambda db: _typing_end(db, shown.event))
            if stopped or seq <= shown.seq:
                self._cosmetics.put(shown.chat, "typing_stop")
            self._typing = shown = None
        if view is None:
            return
        event, chat, seq = view
        if chat not in self._direct_chats:
            return
        now = self._now()
        if shown is None or seq > shown.seq or now - shown.posted_at >= TYPING_REFRESH:
            self._cosmetics.put(chat, "typing")
            self._typing = _Typing(event, chat, now, seq)

    # state

    async def _open(self):
        if self._config is None and not self.configure():
            raise ConfigError("the iMessage channel is not enabled")
        if self._key is None:
            self._key, enabled = await self._db(
                lambda db: _initialize(db, self._enabled_at), True
            )
            self._enabled_at = enabled

    def _digest(self, kind, value):
        return hmac.new(self._key, f"{kind}\0{value}".encode(), "sha256").hexdigest()[
            :32
        ]

    async def prune(self) -> None:
        """Delete inbox media older than inbox.KEEP; at most once an hour."""
        now = self._now()
        if self._pruned_at and now - self._pruned_at < timedelta(hours=1):
            return
        self._pruned_at = now
        await self._blocking(inbox.prune, now)

    async def _db(self, operation, write=False):
        def run():
            with closing(connect("agent")) as db, transaction(db, write=write):
                return operation(db)

        return await self._blocking(run)

    async def _blocking(self, function, *args, **kwargs):
        """Run in a worker thread; on cancel, join the bounded worker first."""
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _blocking_cancellable(self, _cancel, _function, /, *args, **kwargs):
        """Run in a worker thread; on cancel, trip `_cancel` and join the worker."""
        task = asyncio.create_task(asyncio.to_thread(_function, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            _cancel.set()
            joined = asyncio.gather(task, return_exceptions=True)
            while not joined.done():
                try:
                    await asyncio.shield(joined)
                except asyncio.CancelledError:
                    # A second cancel must not detach the still-running worker.
                    continue
            raise

    async def _chat_backoff(self, thread, retry_after=0):
        """Back the chat off, at least `retry_after` seconds (Linq's 429)."""

        def write(db):
            row = db.execute(
                "SELECT retry_delay_seconds FROM imessage_sync WHERE external_thread=?",
                (thread,),
            ).fetchone()
            delay = max(
                min(max(BACKOFF_FLOOR, 2 * ((row and row[0]) or 0)), BACKOFF_CEILING),
                retry_after,
            )
            db.execute(
                """UPDATE imessage_sync SET retry_at=?,retry_delay_seconds=?
                WHERE external_thread=?""",
                (_iso(self._now() + timedelta(seconds=delay)), delay, thread),
            )

        await self._db(write, True)

    def _backoff(self, reason):
        self._delay = min(max(BACKOFF_FLOOR, 2 * self._delay), BACKOFF_CEILING)
        self._retry_at = self._now() + timedelta(seconds=self._delay)
        self._degrade(reason)

    def _degrade(self, reason):
        reason = reason if reason in _REASONS else "internal_error"
        if self._state != "disabled":
            self._state, self._reason = "degraded", reason
        _LOG.warning("imessage degraded reason=%s", reason)

    def _ok(self):
        self._delay, self._retry_at = 0, None
        self._state, self._reason = "ready", None
        self._last_success = _iso(self._now())


def check(config: Config, client: Linq, out=sys.stdout) -> int:
    """GET-only health check: print counts, never ids, numbers, or text."""

    def say(name, value):
        print(f"{name}: {value}", file=out)

    try:
        numbers = client.list_phone_numbers()
        say("line_on_account", "yes" if config.line in numbers else "no")
        chats, direct = _direct_chats(config, client)
        say("chats", len(chats))
        say("direct_chats", len(direct))
        if len(direct) != 1:
            return 1
        messages = client.list_messages(
            direct[0], datetime.now(UTC) - timedelta(days=1)
        )
        kinds = {"text": 0, "attachment_only": 0, "empty": 0}
        refused = 0
        for record in messages.records:
            message = inbound(record, direct[0], config.allowlist)
            if message is None:
                refused += 1
            else:
                kinds[message.kind] += 1
        say("messages", len(messages.records))
        say("complete", "yes" if messages.complete else "no")
        order = {True: "newest_first", False: "oldest_first", None: "unknown"}
        say("order", order[messages.newest_first])
        for kind, count in kinds.items():
            say(f"inbound_{kind}", count)
        say("not_inbound", refused)
        return 0 if config.line in numbers else 1
    except LinqError as error:
        say("error", f"{error.reason} status={error.status} code={error.code}")
        return 1


def _direct_chats(config: Config, client: Linq) -> tuple[list[dict], list[str]]:
    """Every chat with the allowed sender, and the ids of the direct ones."""
    chats = client.list_chats()
    found = (direct_chat(r, config.line, config.allowlist) for r in chats)
    return chats, [c for c in found if c]


def share_contact_card(config: Config, client: Linq, out=sys.stdout) -> int:
    """Share the line's contact card (configured in Linq) into the one direct chat.

    One request, never retried; a rerun shares again (Linq shows the prompt at
    most once a day). Prints only the outcome, never an id, number, or card field.
    """
    try:
        _, direct = _direct_chats(config, client)
        if len(direct) != 1:
            print(f"error: expected one direct chat, found {len(direct)}", file=out)
            return 1
        client.chat_action("share_contact_card", direct[0])
    except LinqError as error:
        print(
            f"error: {error.reason} status={error.status} code={error.code}", file=out
        )
        if error.code == 2012:
            print("the line has no active contact card; set it up in Linq", file=out)
        return 1
    print("contact card shared", file=out)
    return 0


def webhook_target(public_url: str) -> str:
    """The subscription target: the https origin, LINQ_WEBHOOK_PATH, and the version."""
    url = urlsplit(public_url)
    if url.scheme != "https" or not url.hostname or url.query or url.fragment:
        raise ValueError("PUBLIC_URL must be an https URL without a query")
    path = url.path.rstrip("/")
    if not path.endswith(LINQ_WEBHOOK_PATH):
        path += LINQ_WEBHOOK_PATH
    return f"https://{url.netloc}{path}?version={WEBHOOK_VERSION}"


def subscriptions(client: Linq, out=sys.stdout) -> int:
    """GET-only: print each subscription's id, target, and events; never a secret."""
    try:
        items = client.list_webhook_subscriptions()
    except LinqError as error:
        print(
            f"error: {error.reason} status={error.status} code={error.code}", file=out
        )
        return 1
    for item in items:
        events = item.get("subscribed_events")
        events = ",".join(map(str, events)) if isinstance(events, list) else "?"
        print(
            f"{_shown(item.get('id'))} {_shown(item.get('target_url'))} {events}",
            file=out,
        )
    print(f"subscriptions: {len(items)}", file=out)
    return 0


def subscribe(config: Config, client: Linq, public_url: str, env_file, out=sys.stdout):
    """Create the subscription for SUBSCRIBED_EVENTS and save its signing secret
    to `env_file` as LINQ_WEBHOOK_SECRET. When one already targets this URL, add
    any missing event to it in place (its secret and the .env stay as they are);
    rerun after a release that handles a new event type."""
    try:
        target = webhook_target(public_url)
    except ValueError as error:
        print(f"error: {error}", file=out)
        return 2
    body = {
        "target_url": target,
        "subscribed_events": list(SUBSCRIBED_EVENTS),
        "phone_numbers": [config.line],
    }
    try:
        existing = [
            item
            for item in client.list_webhook_subscriptions()
            if item.get("target_url") == target
        ]
        if existing:
            return _add_events(client, existing[0], out)
        try:
            created = client.create_webhook_subscription(body)
        except LinqError as error:
            # Some plans refuse the number filter (403, code 2006) even for the
            # account's own line. Subscribe to every number; the sender
            # allowlist still applies to what the poll admits.
            if (error.status, error.code) != (403, 2006):
                raise
            print(
                "number filter refused (Linq 2006); subscribing to all numbers",
                file=out,
            )
            del body["phone_numbers"]
            created = client.create_webhook_subscription(body)
    except LinqError as error:
        print(
            f"error: {error.reason} status={error.status} code={error.code}", file=out
        )
        return 1
    secret = created.get("signing_secret")
    shown = f"subscription {_shown(created.get('id'))} -> {_shown(created.get('target_url'))}"
    if not isinstance(secret, str) or parse_secret(secret)[0] != "set":
        print(f"error: created {shown} without a valid signing secret", file=out)
        return 1
    try:
        write_env_value(env_file, SECRET_ENV, secret)
    except OSError as error:
        # The secret exists only in Linq's answer: it cannot be recovered, and a
        # rerun refuses the existing target. Never print the secret itself.
        print(
            f"error: created {shown} but could not save its signing secret to "
            f"{env_file} ({type(error).__name__}); delete that subscription in "
            "Linq, then run subscribe again",
            file=sys.stderr,
        )
        return 1
    print(f"created {shown}; signing secret saved to {env_file}", file=out)
    return 0


def _add_events(client: Linq, item: dict, out) -> int:
    shown = _shown(item.get("id"))
    events = item.get("subscribed_events")
    if not isinstance(item.get("id"), str) or not isinstance(events, list):
        print(f"error: subscription {shown} is malformed; nothing changed", file=out)
        return 1
    missing = [event for event in SUBSCRIBED_EVENTS if event not in events]
    if not missing:
        print(f"subscription {shown} is up to date; nothing changed", file=out)
        return 0
    client.update_webhook_subscription(
        item["id"], {"subscribed_events": [*events, *missing]}
    )
    print(f"subscription {shown}: added {','.join(missing)}", file=out)
    return 0


def _shown(value) -> str:
    """A short printable value from a Linq answer, or `?`."""
    if isinstance(value, str) and 0 < len(value) <= 512 and value.isprintable():
        return value
    return "?"


def write_env_value(path: Path, name: str, value: str) -> None:
    """Set `name=value` in a .env atomically (mode 0600), replacing any old line."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    assignment = re.compile(rf"\s*(?:export\s+)?{re.escape(name)}\s*=")
    kept = [line for line in lines if not assignment.match(line)]
    text = "\n".join([*kept, f"{name}={value}"]) + "\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


USAGE = (
    "usage: python -m nm_svc_agent.imessage"
    " check | subscriptions | subscribe PUBLIC_URL | share-contact-card"
)


def main(
    argv=None,
    environ=None,
    transport: Transport = _https,
    out=sys.stdout,
    env_file=None,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv not in (["check"], ["subscriptions"], ["share-contact-card"]) and not (
        len(argv) == 2 and argv[0] == "subscribe"
    ):
        print(USAGE, file=out)
        return 2
    if environ is None:
        from nm_core.config import CHECKOUT, load_env

        environ = dict(os.environ)
        load_env(CHECKOUT, environ=environ)
        home = environ.get("NM_HOME")
        env_file = env_file or (Path(home).expanduser() if home else CHECKOUT) / ".env"
    try:
        config = Config.from_env(environ)
    except ConfigError as error:
        print(f"error: {error}", file=out)
        return 1
    if argv[0] == "subscribe":
        if env_file is None:
            raise ValueError("env_file is required with an injected environment")
        client = Linq(config, transport=transport)
        return subscribe(config, client, argv[1], Path(env_file), out)
    if argv[0] == "share-contact-card":
        return share_contact_card(config, Linq(config, transport=transport), out)
    client = Linq(config, transport=transport, allow_send=False)
    if argv[0] == "subscriptions":
        return subscriptions(client, out)
    return check(config, client, out)


if __name__ == "__main__":
    sys.exit(main())
