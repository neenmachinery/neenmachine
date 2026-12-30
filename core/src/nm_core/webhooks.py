"""The public webhook paths: the only public ingress (NM-256, NM-304).

Tailscale Funnel on WEBHOOK_HTTPS serves only the paths in PUBLIC_WEBHOOKS, each
proxied to its owner service's dedicated loopback listener (never Caddy), each
verified with its provider's signature by that listener.
"""

from collections.abc import Mapping
from dataclasses import dataclass

WEBHOOK_HTTPS = 8443


@dataclass(frozen=True)
class PublicWebhook:
    path: str
    owner: str  # the service that runs the listener
    port_env: str
    default_port: int
    verifier: str

    def port(self, env: Mapping[str, str]) -> int:
        """The owner's loopback listener port: `port_env`, else the default."""
        value = env.get(self.port_env) or str(self.default_port)
        if not (value.isascii() and value.isdecimal() and len(value) <= 5):
            raise ValueError(f"{self.port_env} must be a port number from 1 to 65535")
        port = int(value)
        if not 1 <= port <= 65535:
            raise ValueError(f"{self.port_env} must be a port number from 1 to 65535")
        return port


LINQ = PublicWebhook(
    "/webhooks/linq", "agent", "NM_AGENT_WEBHOOK_PORT", 8082, "standard-webhooks"
)
PUBLIC_WEBHOOKS = (LINQ,)

LINQ_WEBHOOK_PATH = LINQ.path
WEBHOOK_PORT_ENV = LINQ.port_env


def webhook_port(env: Mapping[str, str]) -> int:
    """The agent's loopback Linq webhook listener port (default 8082)."""
    return LINQ.port(env)
