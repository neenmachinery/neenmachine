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


def checks(servers: dict) -> list[tuple[str, bool, str]]:
    """(server, good, text) per server: definition valid and last catalog state."""
    result = []
    for name, state in sorted(servers.items()):
        code = str(state.get("state"))[:40]
        tools = state.get("tools") if type(state.get("tools")) is int else 0
        if code == "invalid":
            result.append((name, False, "invalid server.toml"))
        else:
            result.append((name, code == "ready", f"catalog {code}, {tools} tools"))
    return result
