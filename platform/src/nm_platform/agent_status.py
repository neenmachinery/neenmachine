"""Read and check only safe operating facts from the loopback agent API."""

import json
import re
from datetime import datetime
from http.client import HTTPConnection, HTTPException

from nm_core.manifest import LOOPBACK

CAUSES = {
    "socket_unavailable",
    "protocol_mismatch",
    "policy_mismatch",
    "mcp_unavailable",
    "stream_interrupted",
    "configuration_invalid",
}
# Callback paste is optional until the pinned release supports it.
REQUIRED = {
    "session_mcp_bindings",
    "delivery_id",
    "delivery_session_guard",
    "user_message_delivery_id",
    "multi_controller",
    "approval_reconnect",
    "approval_history",
    "approval_restart_reason",
    "mcp_management_v1",
    "turn_reconnect",
    "resume_attach",
    "session_replay_seq",
    "in_flight_replay",
    "served_turn_end",
    "account_list_idle_v1",
    "send_host_context",
}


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
        type(count.get(key)) is int and 0 <= count[key] <= 1 and count.get(cap) == 1
        for key, cap in (
            ("controllers", "controller_limit"),
            ("sessions", "session_limit"),
        )
    )


def describe(status):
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
        f"ready; zeta {revision}; protocol {protocol}; controllers {count.get('controllers', '?')}/1; "
        f"residents {count.get('sessions', '?')}/1; last reconnect {reconnect}"
    )


def checks(status, pin):
    features = status.get("capabilities")
    limits = status.get("limits")
    daily = limits.get("daily") if isinstance(limits, dict) else None
    yield "engine ready", status.get("engine") == "ready"
    yield "zeta revision matches pin", bool(pin and status.get("zeta_revision") == pin)
    yield "protocol 1.2", status.get("protocol_version") == "1.2"
    yield (
        "required capabilities",
        isinstance(features, list) and all(feature in features for feature in REQUIRED),
    )
    yield "controller and resident caps", _bounds(status)
    yield (
        "daily limits configured",
        isinstance(daily, dict)
        and all(
            type(daily.get(k)) is int and daily[k] > 0
            for k in ("request_limit", "token_limit")
        ),
    )
