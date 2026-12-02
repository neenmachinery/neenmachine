"""Configured local listeners and platform-owned HTTPS ports."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from nm_core.manifest import Manifest

GATEWAY_HTTPS = 443
ACHILLES_HTTPS = 8443
PAGES_HTTPS = 10000
ACHILLES_PORT_SETTING = "ACHILLES_HOSTED_APP_PORT"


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
    achilles: int | None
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
    hosted = env.get(ACHILLES_PORT_SETTING)
    achilles = _port(ACHILLES_PORT_SETTING, hosted) if hosted else None
    owners = {
        GATEWAY_HTTPS: "Serve gateway HTTPS",
        ACHILLES_HTTPS: "Serve hosted Achilles HTTPS",
        PAGES_HTTPS: "Serve pages HTTPS",
    }
    for name, port in [
        ("NM_GATEWAY_PORT", gateway),
        ("NM_CADDY_ADMIN_PORT", admin),
        ("NM_PAGES_PORT", pages),
        (ACHILLES_PORT_SETTING, achilles),
        *((f"{name} service port", port) for name, port in services.items()),
    ]:
        if port is None:
            continue
        if port in owners:
            raise ValueError(f"{name} conflicts with {owners[port]} ({port})")
        owners[port] = name
    return ListenerPorts(admin, pages, achilles, set(owners))
