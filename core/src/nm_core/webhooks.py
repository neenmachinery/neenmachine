"""The public webhook paths: the only public ingress (NM-256, NM-304).

Tailscale Funnel on WEBHOOK_HTTPS serves only the POST paths in PUBLIC_WEBHOOKS,
each proxied to its owner service's dedicated loopback listener (never Caddy),
each verified with its provider's signature by that listener. A path is mapped
when its owner service exists. This table is the one place that adds a public
path; change it only in a reviewed PR (doctor fails on any other Serve handler).
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .pages import pages_origins

WEBHOOK_HTTPS = 8443


@dataclass(frozen=True)
class WebhookListener:
    """One owner service's dedicated loopback webhook listener."""

    owner: str  # the service that runs the listener
    port_env: str
    default_port: int

    def port(self, env: Mapping[str, str]) -> int:
        """The listener's loopback port: `port_env`, else the default."""
        value = env.get(self.port_env) or str(self.default_port)
        if not (value.isascii() and value.isdecimal() and len(value) <= 5):
            raise ValueError(f"{self.port_env} must be a port number from 1 to 65535")
        port = int(value)
        if not 1 <= port <= 65535:
            raise ValueError(f"{self.port_env} must be a port number from 1 to 65535")
        return port


@dataclass(frozen=True)
class PublicWebhook:
    path: str
    listener: WebhookListener
    verifier: str

    @property
    def owner(self) -> str:
        return self.listener.owner


AGENT_LISTENER = WebhookListener("agent", "NM_AGENT_WEBHOOK_PORT", 8082)
ACTIVITY_LISTENER = WebhookListener("activity", "NM_ACTIVITY_WEBHOOK_PORT", 8083)

LINQ = PublicWebhook("/webhooks/linq", AGENT_LISTENER, "standard-webhooks")
PUBLIC_WEBHOOKS = (
    LINQ,
    PublicWebhook("/webhooks/github", ACTIVITY_LISTENER, "x-hub-signature-256"),
    PublicWebhook("/webhooks/linear", ACTIVITY_LISTENER, "linear-signature"),
    PublicWebhook("/webhooks/slack", ACTIVITY_LISTENER, "slack-v0"),
    PublicWebhook("/webhooks/google", ACTIVITY_LISTENER, "channel-token"),
)

LINQ_WEBHOOK_PATH = LINQ.path
WEBHOOK_PORT_ENV = AGENT_LISTENER.port_env


def webhook_port(env: Mapping[str, str]) -> int:
    """The agent's loopback Linq webhook listener port (default 8082)."""
    return AGENT_LISTENER.port(env)


def public_webhooks(services: Iterable[str]) -> tuple[PublicWebhook, ...]:
    """The rows whose owner service exists, in table order."""
    present = set(services)
    return tuple(row for row in PUBLIC_WEBHOOKS if row.owner in present)


def owned_paths(owner: str) -> tuple[str, ...]:
    """The public paths one owner's listener serves."""
    return tuple(row.path for row in PUBLIC_WEBHOOKS if row.owner == owner)


def webhook_listeners(services: Iterable[str]) -> tuple[WebhookListener, ...]:
    """The listeners of the present owners, each once, in table order."""
    return tuple(dict.fromkeys(row.listener for row in public_webhooks(services)))


def public_url(path: str, env: Mapping[str, str]) -> str:
    """The public Funnel URL of one webhook path: Serve shares one host, which
    NM_PAGES_ORIGIN names, so the URL is that host on WEBHOOK_HTTPS. Raises
    ValueError when NM_PAGES_ORIGIN is unset or not an exact origin."""
    if path not in {row.path for row in PUBLIC_WEBHOOKS}:
        raise ValueError("not a public webhook path")
    pages, _ = pages_origins(env.get("NM_PAGES_ORIGIN", ""))
    host = pages.removeprefix("https://").rsplit(":", 1)[0]
    return f"https://{host}:{WEBHOOK_HTTPS}{path}"
