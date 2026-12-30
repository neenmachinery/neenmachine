"""The activity webhook listener: its own loopback port, never behind Caddy.

It serves the activity rows of `nm_core.webhooks.PUBLIC_WEBHOOKS`, so the Funnel
mappings that `bin/nm expose` makes and doctor checks always have a target.
Each path answers 401 until a later release adds its secret, verify, and handle;
`/webhooks/slack` is served by `slack.ROUTE`, and `/webhooks/google` checks Calendar
channel notifications (`calendar.Channels`).
"""

import asyncio
import os

from nm_core.manifest import LOOPBACK
from nm_core.webhook_listener import Listener, unconfigured
from nm_core.webhooks import ACTIVITY_LISTENER, owned_paths

from . import calendar, runner, slack


def listener() -> Listener:
    routes = {path: unconfigured(path) for path in owned_paths("activity")}
    routes[slack.PATH] = slack.ROUTE.route()
    routes[calendar.PATH] = runner.GOOGLE.channels.route()
    return Listener("activity", routes.values())


async def serve(listener: Listener) -> asyncio.Server | None:
    """The server on NM_ACTIVITY_WEBHOOK_PORT, or None when it cannot bind."""
    return await listener.serve(LOOPBACK, ACTIVITY_LISTENER.port(os.environ))
