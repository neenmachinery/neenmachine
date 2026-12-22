"""Dependency-neutral Linq iMessage message-size and aggregate-release limits.

Imported by both `imessage.py` and `main_thread.py` so `main_thread.py` never
depends on the adapter. Single-message transport validation and prospective
held-reply aggregate admission share this exact contract.
"""

from __future__ import annotations

from collections.abc import Sequence

# Linq V3 text part limit, measured in UTF-16 code units.
MAX_TEXT_UNITS = 10_000
# Linq V3 maximum parts per message: 1 coalesced text part + at most 99 media.
MAX_MESSAGE_PARTS = 100
MAX_RELEASE_MEDIA = MAX_MESSAGE_PARTS - 1
# Per-call attachment ceiling (`message_tool.MAX_ATTACHMENTS`).
MAX_CALL_MEDIA = 10
REPLY_SEPARATOR = "\n\n"


def utf16_units(text: str) -> int:
    """Count UTF-16 code units (BMP = 1, astral / surrogate pair = 2)."""
    return len(text.encode("utf-16-le")) // 2


def join_reply_texts(texts: Sequence[str]) -> str:
    """Join held message texts deterministically for one coalesced Linq text part."""
    return REPLY_SEPARATOR.join(texts)
