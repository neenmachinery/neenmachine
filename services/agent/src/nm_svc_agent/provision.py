"""Render zeta policy and check its private protocol from the synced workspace."""

import asyncio
import json
import sys
from pathlib import Path

from nm_core.agent import approval_mode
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
    enforce = approval_mode() == "ask"
    offered = [f"nm__{name}" for name in TOOLS | MUTATIONS]
    allow = [f"nm__{name}" for name in TOOLS] if enforce else offered
    ask = [f"nm__{name}" for name in MUTATIONS] if enforce else []
    # At this pin the registry checks `tools` before approval, denying unlisted
    # calls. Hello's approval default is only ask/allow; never enable yolo.
    return {
        "settings.toml": (
            f"enforce_approvals = {json.dumps(enforce)}\nyolo = false\n"
            f"tools = {json.dumps(offered)}\ndisallowed_tools = {json.dumps(DENY)}\n"
            f"\n[approval]\nallow = {json.dumps(allow)}\nask = {json.dumps(ask)}\n"
            f"deny = {json.dumps(DENY)}\n"
        ),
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
        try:
            result = settings(int(value))
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
    elif command == "probe":
        try:
            asyncio.run(probe(Path(value), approval_mode()))
            result = True
        except Rejected, Unavailable, TimeoutError:
            result = False
    else:
        raise SystemExit("expected settings <port> or probe <socket>")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
