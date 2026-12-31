"""Configured local listeners and platform-owned HTTPS ports."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from nm_core.manifest import Manifest
from nm_core.webhooks import WEBHOOK_HTTPS, public_webhooks, webhook_listeners

GATEWAY_HTTPS = 443
PAGES_HTTPS = 10000
# The optional tailnet-only Serve mapping for the zeta web client (NM-317):
# HTTPS 9443 to NM_ZETA_WEB_PORT on loopback. Zeta owns that process;
# neenmachine only maps it.
ZETA_WEB_HTTPS = 9443


def _port(name: str, value: str) -> int:
    if not (value.isascii() and value.isdecimal() and len(value) <= 5):
        raise ValueError(f"{name} must be a port number from 1 to 65535")
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} must be a port number from 1 to 65535")
    return port


def gateway_port(env: Mapping[str, str]) -> int:
    return _port("NM_GATEWAY_PORT", env.get("NM_GATEWAY_PORT") or "8080")


def admin_port(env: Mapping[str, str]) -> int | None:
    value = env.get("NM_CADDY_ADMIN_PORT") or "2019"
    if value == "off":
        return None
    try:
        return _port("NM_CADDY_ADMIN_PORT", value)
    except ValueError as exc:
        raise ValueError(f"{exc} or off") from None


@dataclass(frozen=True)
class ListenerPorts:
    admin: int | None
    pages: int | None
    # The zeta web client's loopback port when NM_ZETA_WEB_PORT is set.
    zeta_web: int | None
    # Each public webhook path whose owner exists, with its listener's port.
    webhooks: tuple[tuple[str, int], ...]
    reserved: set[int]


def listener_ports(
    manifests: Iterable[Manifest], gateway: int, env: Mapping[str, str]
) -> ListenerPorts:
    admin = admin_port(env)
    services = {service.name: service.port for service in manifests}
    pages = (
        _port("NM_PAGES_PORT", env.get("NM_PAGES_PORT") or "8081")
        if "artifacts" in services
        else None
    )
    zeta_web = (
        _port("NM_ZETA_WEB_PORT", env["NM_ZETA_WEB_PORT"])
        if env.get("NM_ZETA_WEB_PORT")
        else None
    )
    listeners = {
        listener: listener.port(env) for listener in webhook_listeners(services)
    }
    webhooks = tuple(
        (row.path, listeners[row.listener]) for row in public_webhooks(services)
    )
    owners = {
        GATEWAY_HTTPS: "Serve gateway HTTPS",
        PAGES_HTTPS: "Serve pages HTTPS",
    }
    if webhooks:
        owners[WEBHOOK_HTTPS] = "Serve webhook Funnel HTTPS"
    if zeta_web is not None:
        owners[ZETA_WEB_HTTPS] = "Serve zeta web HTTPS"
    for name, port in [
        ("NM_GATEWAY_PORT", gateway),
        ("NM_CADDY_ADMIN_PORT", admin),
        ("NM_PAGES_PORT", pages),
        ("NM_ZETA_WEB_PORT", zeta_web),
        *((listener.port_env, port) for listener, port in listeners.items()),
        *((f"{name} service port", port) for name, port in services.items()),
    ]:
        if port is None:
            continue
        if port in owners:
            raise ValueError(f"{name} conflicts with {owners[port]} ({port})")
        owners[port] = name
    return ListenerPorts(admin, pages, zeta_web, webhooks, set(owners))
