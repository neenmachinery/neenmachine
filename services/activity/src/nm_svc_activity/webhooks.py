"""The activity webhook listener: its own loopback port, never behind Caddy.

It serves the activity rows of `nm_core.webhooks.PUBLIC_WEBHOOKS`, so the Funnel
mappings that `bin/nm expose` makes and doctor checks always have a target.
Each path answers 401 until a later release adds its secret, verify, and handle;
`/webhooks/slack` is served by `slack.ROUTE`.
"""

import asyncio
import os

from nm_core.manifest import LOOPBACK
from nm_core.webhook_listener import Listener, unconfigured
from nm_core.webhooks import ACTIVITY_LISTENER, owned_paths

from . import slack


def listener() -> Listener:
    return Listener(
        "activity",
        [
            slack.ROUTE.route() if path == slack.PATH else unconfigured(path)
            for path in owned_paths("activity")
        ],
    )


async def serve(listener: Listener) -> asyncio.Server | None:
    """The server on NM_ACTIVITY_WEBHOOK_PORT, or None when it cannot bind."""
    return await listener.serve(LOOPBACK, ACTIVITY_LISTENER.port(os.environ))
