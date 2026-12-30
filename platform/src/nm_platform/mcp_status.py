"""Read the mcp gateway's health for `bin/nm status` and `bin/nm doctor`.

Names, states, and counts only: the health reply holds no URLs or credentials.
"""

import json
from http.client import HTTPConnection, HTTPException

from nm_core.manifest import LOOPBACK


def read(port: int) -> dict:
    connection = HTTPConnection(LOOPBACK, port, timeout=2)
    try:
        connection.request("GET", "/mcp/healthz")
        response = connection.getresponse()
        if response.status == 200:
            result = json.loads(response.read(65536))
            servers = result.get("servers") if isinstance(result, dict) else None
            if isinstance(servers, dict):
                return {
                    str(name)[:32]: state
                    for name, state in servers.items()
                    if isinstance(state, dict)
                }
    except OSError, HTTPException, ValueError:
        pass
    finally:
        connection.close()
    return {}


def describe(servers: dict) -> str:
    ready = sum(state.get("state") == "ready" for state in servers.values())
    return f"servers {ready} ready, {len(servers) - ready} not ready"


def _count(state: dict, key: str) -> int:
    return state[key] if type(state.get(key)) is int else 0


def checks(servers: dict) -> list[tuple[str, bool, str]]:
    """(server, good, text) per server definition: valid, last catalog state, and
    the credential source (`broker` or `none`) with its account count. a broker
    server with no connected account is informational, not a failure."""
    result = []
    for name, state in sorted(servers.items()):
        code = str(state.get("state"))[:40]
        if code == "invalid":
            result.append((name, False, "invalid server.toml"))
            continue
        source = state.get("credential")
        source = source if source in ("broker", "none") else "unknown"
        if source == "broker":
            accounts = _count(state, "accounts")
            if not accounts:
                # Setup, not a fault: no account of this provider is connected yet.
                result.append(
                    (
                        name,
                        True,
                        "not connected (informational; connect it on /accounts)",
                    )
                )
                continue
            source += f" ({accounts} account{'' if accounts == 1 else 's'})"
        text = f"catalog {code}, {_count(state, 'tools')} tools, credential {source}"
        result.append((name, code == "ready", text))
    return result
