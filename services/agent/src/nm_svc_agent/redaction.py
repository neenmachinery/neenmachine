"""Best-effort redaction of display text before storage and before any SSE frame.

One function for live and replay views of tool steps. It removes obvious
secrets, the exact private values of this service's environment, and phone
numbers. It is not a guarantee: `[redacted]` stays visible so the operator sees
that something was removed.
"""

import os
import re
from urllib.parse import quote

from nm_core.config import load_env
from nm_core.web import REPO_ROOT

REDACTED = "[redacted]"
PHONE = "[phone]"
# A secret that crosses a cut still matches inside this margin.
MARGIN = 2048
# Exact private values; shorter values would redact ordinary text.
MIN_PRIVATE = 6
# A secret's key, before its value: a command-line flag, or a name with `=`/`:`.
_FLAG = r"(--?(?:password|passwd|token|secret|api-key|apikey)(?:=|\s+))"
# Starts only at a name's first character and never gives the name back, so a
# long name is scanned once (linear, not quadratic).
_NAMED = (
    r"((?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?(?:api[_-]?key|secret|token"
    r"|passw(?:or)?d|pwd|credentials?))[A-Za-z0-9_-]++[\"']?\s*+[=:]\s*+)"
)
_VALUE = r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
_SECRETS = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?"
            r"(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
        ),
        REDACTED,
    ),
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
            r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|glpat-[A-Za-z0-9_-]{20,})"
        ),
        REDACTED,
    ),
    (re.compile(r"(?i)\b(authorization\s*:\s*)[^\s'\"]+(?:\s+[^\s'\"]+)?"), None),
    (re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}"), None),
    (re.compile(r"(://)[^/\s:@]+:[^/\s@]+(@)"), None),
    (
        re.compile(
            r"(?i)([?&](?:access_token|api_?key|key|token|secret|password|sig"
            r"|signature)=)[^&\s#'\"]+"
        ),
        None,
    ),
    (re.compile(_FLAG + _VALUE, re.IGNORECASE), None),
    (re.compile(_NAMED + _VALUE, re.IGNORECASE), None),
)
# E.164 (the iMessage handle rule), then North American 10-digit forms with a
# valid area code and exchange, optionally after +1 or 1. A number starts after
# a non-word character or a JSON escape (`\n+1...` or `\u000b+1...` in encoded
# arguments).
_START = r"(?:(?<=\\[nrtbf])|(?<=\\u[0-9a-fA-F]{4})|(?<![\w+]))"
_PHONES = re.compile(
    _START + r"\+[1-9][0-9]{7,14}(?![0-9])"
    r"|" + _START + r"(?:\+?1[-. ]?)?(?:\([2-9][0-9]{2}\)[-. ]?|[2-9][0-9]{2}[-. ]?)"
    r"[2-9][0-9]{2}[-. ]?[0-9]{4}(?!\w)"
)


# This service's private values, read once by `load()` at startup.
_private = ()


def load():
    """Read the private values once: the process environment, then the service
    `.env` for keys the process lacks (as `load_env` fills them).

    Never exported into `os.environ`, so no child process inherits them.
    """
    global _private
    settings = dict(os.environ)
    load_env(REPO_ROOT, environ=settings)
    _private = _private_values(settings)


def _forms(value):
    """A private value as text can hold it: raw, URL-encoded, and for a phone
    number also its digits without `+` and, for +1, the 10-digit national form."""
    forms = {value, quote(value, safe="")}
    if value.startswith("+") and value[1:].isdigit():
        forms.add(value[1:])
        if value.startswith("+1") and len(value) == 12:
            forms.add(value[2:])
    return forms


def _private_values(environ):
    # Imported here: imessage imports the main thread, which projects steps.
    from .imessage import API_KEY_ENV, LINE_ENV, SENDERS_ENV, normalize_handle
    from .webhook import SECRET_ENV

    raw = [
        environ.get(name, "")
        for name in (API_KEY_ENV, LINE_ENV, SECRET_ENV, "GH_TOKEN")
    ]
    raw += environ.get(SENDERS_ENV, "").split(",")
    values = set()
    for value in raw:
        for form in (value.strip(), normalize_handle(value) or ""):
            values |= _forms(form)
    return sorted((v for v in values if len(v) >= MIN_PRIVATE), key=len, reverse=True)


def _exact(values):
    """One pattern for the exact private values, any case; None without any."""
    return values and re.compile("|".join(map(re.escape, values)), re.IGNORECASE)


def redact(text, environ=None):
    """Remove secrets, private values, and phone numbers from display text.

    By default the private values are the ones `load()` read at startup.
    """
    exact = _exact(_private if environ is None else _private_values(environ))
    if exact:
        text = exact.sub(REDACTED, text)
    for pattern, replacement in _SECRETS:
        text = pattern.sub(
            replacement
            if replacement
            else lambda m: (
                m.group(1) + REDACTED + (m.group(2) if m.re.groups > 1 else "")
            ),
            text,
        )
    return _PHONES.sub(PHONE, text)


def bounded(text, limit, environ=None):
    """(redacted text of at most `limit` characters, whether it was cut).

    Only a bounded window is redacted: the margin lets a secret that crosses
    the cut still match. A redaction shortens the text, which would pull the
    window's edge, where a secret can be split, into the kept part: then the
    window grows until the edge is again a margin past the cut.
    """
    window = limit + MARGIN
    while True:
        redacted = redact(text[:window], environ)
        if window >= len(text) or len(redacted) >= limit + MARGIN:
            return redacted[:limit], len(redacted) > limit
        window *= 2


# What a growing text can still turn into a match, by the patterns above: the
# last word (every secret pattern ends inside one, or at a word as a key's
# value); a quoted value whose key it follows; a run of phone characters (a
# number spans several words); a private value's start.
_THROUGH_LAST_SPACE = re.compile(r"(?s).*\s")
_OPEN_QUOTE = re.compile(f"(?:{_FLAG}|{_NAMED})([\"'])", re.IGNORECASE)
_PHONE_CHARS = frozenset("0123456789+().- ")
# Longer than any `_PHONES` match (17 characters) plus its lookbehind.
_PHONE_SPAN = 24
_LOOK_BACK = 4 * _PHONE_SPAN


def stable_prefix(text):
    """The prefix of a growing `text` whose redaction no later text can change:
    what is safe to send before the rest arrives. Linear in `text`, and every
    look-back past the last word is bounded."""
    found = _THROUGH_LAST_SPACE.match(text)
    cut = _phone_start(text, found.end() if found else 0)
    return text[: _private_start(text, _quote_start(text, cut))]


def _phone_start(text, cut):
    """Before a trailing run of phone characters that holds a digit: a number
    there may still grow. A run longer than the look-back is cut where no
    number or private value crosses."""
    start = cut
    floor = max(0, cut - _LOOK_BACK)
    while start > floor and text[start - 1] in _PHONE_CHARS:
        start -= 1
    if not any(c.isdigit() for c in text[start:cut]):
        return cut
    if start == 0 or text[start - 1] not in _PHONE_CHARS:
        return start  # the whole run
    while (crossing := _crossing(text, start)) is not None:
        start = crossing
    return start


def _crossing(text, at):
    """The start of a phone number or private value that crosses `at`, or None."""
    exact = _exact(_private)
    patterns = [_PHONES, *([exact] if exact else [])]
    width = max([_PHONE_SPAN, *map(len, _private)])
    end = min(len(text), at + width + 1)
    for start in range(max(0, at - width), at):
        for pattern in patterns:
            match = pattern.match(text, start, end)
            if match and match.end() > at:
                return start
    return None


def _quote_start(text, cut):
    """At the opening quote of a secret's quoted value that is not closed yet."""
    window = max(0, cut - MARGIN)
    for match in _OPEN_QUOTE.finditer(text, window, cut):
        quote = match.end() - 1
        if text.find(match.group(3), quote + 1, cut) < 0:
            return quote
    return cut


def _private_start(text, cut):
    """Before a private value that crosses the cut and may still be completing
    (a raw value can hold spaces)."""
    tail = text[max(0, cut - _LOOK_BACK) : cut].lower()
    start = cut
    for value in map(str.lower, _private):
        for size in range(min(len(value) - 1, len(tail)), 0, -1):
            rest = value[size:]
            if tail.endswith(value[:size]) and rest.startswith(
                text[cut : cut + len(rest)].lower()
            ):
                start = min(start, cut - size)
                break
    return start
