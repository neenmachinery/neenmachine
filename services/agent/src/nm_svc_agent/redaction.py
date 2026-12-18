"""Best-effort redaction of display text before storage and before any SSE frame.

One function for live and replay views of tool steps. It removes obvious
secrets, the exact private values of this service's environment, and phone
numbers. It is not a guarantee: `[redacted]` stays visible so the operator sees
that something was removed.
"""

import os
import re

REDACTED = "[redacted]"
PHONE = "[phone]"
# A secret that crosses a cut still matches inside this margin.
MARGIN = 2048
# Exact private values; shorter values would redact ordinary text.
MIN_PRIVATE = 6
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
    (
        re.compile(
            r"(?i)(--?(?:password|passwd|token|secret|api-key|apikey)(?:=|\s+))"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
        ),
        None,
    ),
    (
        re.compile(
            # Starts only at a name's first character and never gives the
            # name back, so a long name is scanned once (linear, not quadratic).
            r"(?i)((?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?(?:api[_-]?key|secret|token"
            r"|passw(?:or)?d|pwd|credentials?))[A-Za-z0-9_-]++[\"']?\s*+[=:]\s*+)"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
        ),
        None,
    ),
)
# E.164 (the iMessage handle rule), then North American 10-digit forms with a
# valid area code and exchange, optionally after +1 or 1.
_PHONES = re.compile(
    r"(?<![\w+])\+[1-9][0-9]{7,14}(?![0-9])"
    r"|(?<![\w+])(?:\+?1[-. ]?)?(?:\([2-9][0-9]{2}\)[-. ]?|[2-9][0-9]{2}[-. ]?)"
    r"[2-9][0-9]{2}[-. ]?[0-9]{4}(?!\w)"
)


def _private_values(environ):
    # Imported here: imessage imports the main thread, which projects steps.
    from .imessage import API_KEY_ENV, LINE_ENV, SENDERS_ENV, normalize_handle

    values = {environ.get(name, "").strip() for name in (API_KEY_ENV, LINE_ENV)}
    values.add(environ.get("GH_TOKEN", "").strip())
    for sender in environ.get(SENDERS_ENV, "").split(","):
        values.add(sender.strip())
        values.add(normalize_handle(sender) or "")
    values.add(normalize_handle(environ.get(LINE_ENV, "")) or "")
    return sorted((v for v in values if len(v) >= MIN_PRIVATE), key=len, reverse=True)


def redact(text, environ=None):
    """Remove secrets, private values, and phone numbers from display text."""
    values = _private_values(os.environ if environ is None else environ)
    if values:
        exact = "|".join(map(re.escape, values))
        text = re.sub(exact, REDACTED, text, flags=re.IGNORECASE)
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
