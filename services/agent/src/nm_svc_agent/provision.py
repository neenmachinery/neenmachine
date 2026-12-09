"""Render zeta policy and check its private protocol from the synced workspace."""

import asyncio
import json
import sys
from pathlib import Path

from nm_core.manifest import LOOPBACK

from .mutations import MUTATIONS
from .tools import MCP_PATH, TOOLS
from .zeta_client import Rejected, Unavailable, probe

# The exact allowlist also excludes built-ins added by a future pin.
DENY = [
    "agent",
    "agent_send",
    "ask_parent",
    "bash",
    "code",
    "edit",
    "fetch",
    "finish",
    "inbox",
    "list_attention",
    "project",
    "read",
    "recall_history",
    "relay",
    "request_attention",
    "resolve_attention",
    "session_push",
    "skill",
    "task",
    "todo",
    "websearch",
    "write",
]


def settings(port):
    allow = json.dumps([f"nm__{name}" for name in TOOLS])
    ask = json.dumps([f"nm__{name}" for name in MUTATIONS])
    offered = json.dumps([f"nm__{name}" for name in TOOLS | MUTATIONS])
    deny = json.dumps(DENY)
    return {
        "settings.toml": f"enforce_approvals = true\ntools = {offered}\ndisallowed_tools = {deny}\n\n[approval]\nallow = {allow}\nask = {ask}\ndeny = {deny}\n",
        "mcp.json": json.dumps(
            {
                "servers": {
                    "nm": {
                        "transport": "streamable-http",
                        "url": f"http://{LOOPBACK}:{port}{MCP_PATH}",
                    }
                }
            }
        ),
    }


def main():
    command, value = sys.argv[1:]
    if command == "settings":
        result = settings(int(value))
    elif command == "probe":
        try:
            asyncio.run(probe(Path(value)))
            result = True
        except Rejected, Unavailable, TimeoutError:
            result = False
    else:
        raise SystemExit("expected settings <port> or probe <socket>")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
