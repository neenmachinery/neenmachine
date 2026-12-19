"""Best-effort patterns for obvious secrets in text.

Shared by the agent's display redaction and the activity ingest check. It is
not a guarantee: it finds well-known token shapes and secret-named values.
"""

import re

REDACTED = "[redacted]"
# A secret's key, before its value: a command-line flag, or a name with `=`/`:`.
FLAG = r"(--?(?:password|passwd|token|secret|api-key|apikey)(?:=|\s+))"
# Starts only at a name's first character and never gives the name back, so a
# long name is scanned once (linear, not quadratic).
NAMED = (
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
    (re.compile(FLAG + _VALUE, re.IGNORECASE), None),
    (re.compile(NAMED + _VALUE, re.IGNORECASE), None),
)


def redact_secrets(text: str) -> str:
    """`text` with each obvious secret value replaced by `[redacted]`."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(
            replacement
            if replacement
            else lambda m: (
                m.group(1) + REDACTED + (m.group(2) if m.re.groups > 1 else "")
            ),
            text,
        )
    return text
