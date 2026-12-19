"""Render zeta policy and check its private protocol from the synced workspace."""

import asyncio
import json
import os
import sys
from importlib.resources import files
from pathlib import Path

from nm_core.manifest import LOOPBACK

from .tools import MCP_PATH
from .zeta_client import MEMORY_MODELS, Rejected, Unavailable, probe


def settings(port):
    # No approvals: every tool zeta offers runs without a prompt. Home `yolo`
    # is the "allow" default; zeta's built-in hard denials still apply.
    # Anthropic rejects subscription OAuth requests without zeta's compat mode.
    # Automatic memory saves to the hosted project's entry memory on this host,
    # with a model of the configured provider so it uses the same account. It
    # is off unless NM_AGENT_AUTO_MEMORY is exactly `true`: the updater's
    # in-flight attempt blocks foreground turns (session_tree_budget_in_flight).
    # AGENTS.md replaces zeta's seeded home identity with the channel rules.
    provider = os.environ.get("NM_AGENT_PROVIDER", "codex")
    if provider not in MEMORY_MODELS:
        raise ValueError("NM_AGENT_PROVIDER must be codex or claude")
    auto = "true" if os.environ.get("NM_AGENT_AUTO_MEMORY") == "true" else "false"
    return {
        "settings.toml": (
            "enforce_approvals = false\nyolo = true\n\n[anthropic]\noauth_compat = true\n"
            f'\n[memory]\nauto = {auto}\nmodel = "{MEMORY_MODELS[provider]}"\n'
        ),
        # Activation merges this into mcp.json as `servers.nm` and keeps the rest.
        "nm_mcp_server": {
            "transport": "streamable-http",
            "url": f"http://{LOOPBACK}:{port}{MCP_PATH}",
        },
        "AGENTS.md": files(__package__).joinpath("agent_rules.md").read_text("utf-8"),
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
            asyncio.run(probe(Path(value)))
            result = True
        except Rejected, Unavailable, TimeoutError:
            result = False
    else:
        raise SystemExit("expected settings <port> or probe <socket>")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
