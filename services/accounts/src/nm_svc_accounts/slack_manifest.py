"""The Slack app every workspace gets: a reviewed constant (NM-305 S12, design 7).

One internal app per workspace, user token only, so it reads what the operator can
read and writes as the operator. The user scopes are every scope a workspace member
can grant to a user token (checked against Slack's scope reference on 2026-12-30);
left out are `admin.*`, `auditlogs:read`, `slackbot.metrics:read`, and
`managed_apps:install` (org owners only), the Sign in with Slack scopes (`openid`,
`email`, `profile`, `identity.*`, which cannot be mixed with others), configuration
and legacy scopes. The `search:read.*` scopes are the ones Slack's MCP server
(`https://mcp.slack.com/mcp`) searches with, so the app turns on MCP
(`settings.is_mcp_enabled`). A `DROPPABLE` scope `apps.manifest.validate` refuses
is dropped and recorded on the connection (`slack_app._validated`); any other
refused scope fails the app, so a core scope is never dropped.

Addresses come from `NM_PAGES_ORIGIN` (the host's tailnet origin): the OAuth
redirect is the gateway (443) callback, the request URL the Funnel webhook path.
No hostname is written here.
"""

from __future__ import annotations

import os

from nm_core.pages import pages_origins
from nm_core.webhooks import WEBHOOK_HTTPS

CALLBACK_PATH = "/accounts/api/oauth/slack/callback"
WEBHOOK_PATH = "/webhooks/slack"
APP_NAME = "neenmachine"

USER_SCOPES = (
    # conversations
    "channels:history",
    "channels:read",
    "channels:write",
    "channels:write.invites",
    "channels:write.topic",
    "groups:history",
    "groups:read",
    "groups:write",
    "groups:write.invites",
    "groups:write.topic",
    "im:history",
    "im:read",
    "im:write",
    "im:write.topic",
    "mpim:history",
    "mpim:read",
    "mpim:write",
    "mpim:write.topic",
    # send and edit as the user
    "chat:write",
    # people and the workspace
    "users:read",
    "users:read.email",
    "users:write",
    "users.profile:read",
    "users.profile:write",
    "usergroups:read",
    "usergroups:write",
    "team:read",
    "team.billing:read",
    "team.preferences:read",
    # content
    "bookmarks:read",
    "bookmarks:write",
    "calls:read",
    "calls:write",
    "canvases:read",
    "canvases:write",
    "emoji:read",
    "files:read",
    "files:write",
    "links:read",
    "links:write",
    "lists:read",
    "lists:write",
    "pins:read",
    "pins:write",
    "reactions:read",
    "reactions:write",
    "reminders:read",
    "reminders:write",
    "remote_files:read",
    "remote_files:share",
    "search:read",
    "search:read.public",
    "search:read.private",
    "search:read.im",
    "search:read.mpim",
    "search:read.files",
    "search:read.users",
    "stars:read",
    "stars:write",
    "todos:read",
    "todos:write",
    # presence
    "dnd:read",
    "dnd:write",
)
# The newer scopes a workspace may not offer yet: only these are dropped when Slack
# refuses them.
DROPPABLE = frozenset(
    scope for scope in USER_SCOPES if scope.startswith("search:read.")
)

USER_EVENTS = (
    "message.channels",
    "message.groups",
    "message.im",
    "message.mpim",
    "reaction_added",
    "reaction_removed",
    "channel_created",
    "member_joined_channel",
)


class NoOrigin(Exception):
    """NM_PAGES_ORIGIN is unset, so the redirect and request URLs are unknown."""


def _app_origin() -> str:
    try:
        _, app = pages_origins(os.environ.get("NM_PAGES_ORIGIN", ""))
    except ValueError:
        raise NoOrigin() from None
    return app


def redirect_url() -> str:
    """The OAuth redirect: the gateway (443, tailnet) callback."""
    return _app_origin() + CALLBACK_PATH


def request_url() -> str:
    """The Events API request URL: the public Funnel path (8443)."""
    return f"{_app_origin()}:{WEBHOOK_HTTPS}{WEBHOOK_PATH}"


def scopes(dropped: list[str] | tuple[str, ...] = ()) -> list[str]:
    return [scope for scope in USER_SCOPES if scope not in dropped]


def manifest(*, events: bool, dropped: list[str] | tuple[str, ...] = ()) -> dict:
    """The wanted manifest. `events` false leaves out the event subscription: the
    app is created first and gets its request URL once the listener knows its
    signing secret (Slack verifies the URL at once)."""
    settings: dict = {
        "org_deploy_enabled": False,
        "socket_mode_enabled": False,
        "token_rotation_enabled": True,
        "is_mcp_enabled": True,
    }
    if events:
        settings["event_subscriptions"] = {
            "request_url": request_url(),
            "user_events": list(USER_EVENTS),
        }
    return {
        "_metadata": {"major_version": 1, "minor_version": 1},
        "display_information": {
            "name": APP_NAME,
            "description": "Reads and writes Slack as you for your neenmachine agents.",
        },
        "oauth_config": {
            "redirect_urls": [redirect_url()],
            "scopes": {"user": scopes(dropped)},
        },
        "settings": settings,
    }


def drifted(exported: dict, wanted: dict) -> bool:
    """True when the exported manifest differs from the wanted one in a field this
    module owns (redirects, user scopes, rotation, MCP, events). MCP is compared only
    when the export names it, so an export that omits it never drifts."""
    mcp = "is_mcp_enabled" in (exported.get("settings") or {})

    def owned(found: dict) -> tuple:
        oauth = found.get("oauth_config") or {}
        settings = found.get("settings") or {}
        events = settings.get("event_subscriptions") or {}
        return (
            frozenset(oauth.get("redirect_urls") or ()),
            frozenset((oauth.get("scopes") or {}).get("user") or ()),
            bool(settings.get("token_rotation_enabled")),
            bool(settings.get("is_mcp_enabled")) if mcp else None,
            events.get("request_url"),
            frozenset(events.get("user_events") or ()),
        )

    return owned(exported) != owned(wanted)
