"""Read and check only safe operating facts from the loopback agent API."""

import json
import re
from datetime import datetime
from http.client import HTTPConnection, HTTPException

from nm_core.agent import FEATURES, MAIN_FEATURES
from nm_core.manifest import LOOPBACK

CAUSES = {
    "socket_unavailable",
    "engine_unavailable",
    "protocol_mismatch",
    "policy_mismatch",
    "mcp_unavailable",
    "stream_interrupted",
    "z1_policy_mismatch",
    "reconciliation_invalid",
    "engine_rejected",
    "history_state_unavailable",
    "delivery_unknown",
}
REQUIRED = {*FEATURES, *MAIN_FEATURES}


def read(port):
    connection = HTTPConnection(LOOPBACK, port, timeout=1)
    try:
        connection.request("GET", "/agent/api/status")
        response = connection.getresponse()
        if response.status == 200:
            result = json.loads(response.read(8192))
            if isinstance(result, dict):
                return result
    except OSError, HTTPException, ValueError:
        pass
    finally:
        connection.close()
    return {}


def _bounds(status):
    count = status.get("resident")
    return isinstance(count, dict) and all(
        type(count.get(key)) is int
        and 0 <= count[key] <= limit
        and count.get(cap) == limit
        for key, cap, limit in (
            ("controllers", "controller_limit", 2),
            ("sessions", "session_limit", 1),
        )
    )


def imessage_state(status):
    """Informational only. Never print arbitrary data from the channel block."""
    channels = status.get("channels")
    channel = channels.get("imessage") if isinstance(channels, dict) else None
    state = channel.get("state") if isinstance(channel, dict) else None
    return (
        state if state in ("disabled", "starting", "ready", "degraded") else "unknown"
    )


def personal_capture_state(status):
    """Informational only. Closed allowlist; never print arbitrary strings."""
    block = status.get("personal_capture")
    state = block.get("state") if isinstance(block, dict) else None
    return state if state in ("enabled", "disabled") else "unknown"


def budget_state(status):
    """Informational only. Closed allowlist; never print arbitrary strings."""
    state = status.get("budget")
    return state if state in ("cleared", "none", "failed") else "unknown"


def relay_senders(status):
    """The configured trusted relay sender count and sync state; no addresses."""
    block = status.get("relay_senders")
    count = block.get("configured") if isinstance(block, dict) else None
    state = block.get("state") if isinstance(block, dict) else None
    count = count if type(count) is int and 0 <= count <= 64 else "?"
    return f"{count} ({state if state in ('set', 'refused') else 'unknown'})"


def code_flow_state(status):
    """Informational only. Closed allowlist; never print arbitrary strings."""
    block = status.get("code_flow")
    if not isinstance(block, dict) or block.get("state") not in (
        "ready",
        "unavailable",
    ):
        return "unknown"
    if block["state"] == "ready":
        return "ready"
    engine = block.get("engine")
    github = block.get("github")
    engine = engine if engine in ("ready", "unavailable") else "unknown"
    github = github if github in ("connected", "missing", "unavailable") else "unknown"
    return f"unavailable (engine {engine}, github {github})"


def fleet_state(status):
    """Informational only: the operator's own zeta serve is outside neenmachine.
    Closed allowlist; the reason is printed only when it is a short plain line."""
    block = status.get("fleet")
    state = block.get("state") if isinstance(block, dict) else None
    if state not in ("ready", "read_only", "unavailable"):
        return "unknown"
    reason = block.get("reason")
    if (
        state != "ready"
        and isinstance(reason, str)
        and re.fullmatch(r"[a-z0-9_ .()'-]{1,120}", reason)
    ):
        return f"{state} ({reason})"
    return state


def describe(status):
    return (
        f"{_describe_engine(status)}; imessage: {imessage_state(status)}; "
        f"personal capture: {personal_capture_state(status)}; "
        f"budget: {budget_state(status)}; relay senders: {relay_senders(status)}; "
        f"code flow: {code_flow_state(status)}; fleet: {fleet_state(status)}"
    )


def _describe_engine(status):
    engine = status.get("engine")
    if engine != "ready":
        cause = status.get("degraded_cause")
        if engine == "connecting":
            return "connecting"
        return "unavailable" + (
            f" ({cause})" if isinstance(cause, str) and cause in CAUSES else ""
        )
    sha = status.get("zeta_revision")
    revision = (
        sha[:9]
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
        else "unknown"
    )
    protocol = "1.2" if status.get("protocol_version") == "1.2" else "unknown"
    try:
        reconnect = datetime.fromisoformat(status.get("last_reconnect_at")).isoformat()
    except ValueError, TypeError:
        reconnect = "unknown"
    count = status["resident"] if _bounds(status) else {}
    return (
        f"ready; zeta {revision}; protocol {protocol}; controllers {count.get('controllers', '?')}/2; "
        f"residents {count.get('sessions', '?')}/1; last reconnect {reconnect}"
    )


def checks(status, pin):
    features = status.get("capabilities")
    yield "engine ready", status.get("engine") == "ready"
    yield "zeta revision matches pin", bool(pin and status.get("zeta_revision") == pin)
    yield "protocol 1.2", status.get("protocol_version") == "1.2"
    yield (
        "required capabilities",
        isinstance(features, list) and all(feature in features for feature in REQUIRED),
    )
    yield "controller and resident caps", _bounds(status)
