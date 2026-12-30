"""One relay trust decision for the rendered rules and the runner (NM-266).

`NM_AGENT_NODES` names at most one personal relay node. Trust is one-way: the
node trusts the hosted address, never the reverse. So the node address is
never a trusted sender, whatever `NM_AGENT_RELAY_SENDERS` says (even when
`NM_AGENT_NODES` is malformed), and a conflict
also keeps dispatch dormant. Logs carry reasons only, never an address.
"""

import logging
import re
from collections.abc import Collection

_LOG = logging.getLogger(__name__)
AGENT_NODES_ENV = "NM_AGENT_NODES"
_RELAY_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)
_RELAY_PROJECT = re.compile(r"[A-Za-z0-9_.-]{1,128}", re.ASCII)
_RELAY_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)


def _valid_relay_address(value: str) -> bool:
    parts = value.split("/")
    return bool(
        len(parts) == 3
        and len(parts[0]) <= 32
        and _RELAY_SLUG.fullmatch(parts[0])
        and _RELAY_PROJECT.fullmatch(parts[1])
        and parts[1] not in {".", ".."}
        and _RELAY_NAME.fullmatch(parts[2])
    )


def _personal_node(raw: str | None) -> tuple[str | None, str | None]:
    """The one valid personal node address, else None and the refusal reason."""
    text = (raw or "").strip()
    if not text:
        return None, None
    parts = [part.strip() for part in text.split(",")]
    if len(parts) != 1:
        multiple = sum(bool(part) for part in parts) > 1
        return None, "multiple_entries" if multiple else "invalid_format"
    profile, sep, address = parts[0].partition("=")
    if not sep:
        return None, "invalid_format"
    if profile.strip() != "personal":
        return None, "unsupported_profile"
    address = address.strip()
    if not _valid_relay_address(address):
        return None, "invalid_address"
    return address, None


def dispatch_node(raw: str | None, senders: Collection[str]) -> str | None:
    """The node to dispatch to, or None (dormant) with one reason-only warning."""
    node, reason = _personal_node(raw)
    if node is not None and node in senders:
        node, reason = None, "sender_conflict"
    if reason:
        _LOG.warning("relay node dispatch dormant: %s", reason)
    return node


def trusted_senders(raw: str | None, senders: list[str]) -> list[str]:
    """The senders to trust: the configured set without any node address.

    Any address named in `NM_AGENT_NODES`, valid or not, is dropped: a malformed
    setting keeps dispatch dormant and must not leave the node trusted inbound.
    """
    named = set(re.split(r"[\s,=]+", raw or "")) - {""}
    kept = [sender for sender in senders if sender not in named]
    if kept != senders:
        _LOG.warning("relay senders: the relay node address is never trusted; dropped")
    return kept
