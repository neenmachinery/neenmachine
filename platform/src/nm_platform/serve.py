"""The deploy checkout's one device-wide Serve lifecycle."""

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass

from nm_core.manifest import LOOPBACK, Manifest
from nm_core.pages import pages_origins

from .ports import GATEWAY_HTTPS, PAGES_HTTPS, gateway_port, listener_ports

TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


@dataclass(frozen=True)
class ServePlan:
    pages_origin: str
    gateway: int
    pages: int

    def mappings(self) -> tuple[tuple[str, int, str], ...]:
        return tuple(
            (name, https, f"http://{LOOPBACK}:{local}")
            for name, https, local in (
                ("gateway", GATEWAY_HTTPS, self.gateway),
                ("pages", PAGES_HTTPS, self.pages),
            )
        )


def serve_plan(manifests: Mapping[str, Manifest], env: Mapping[str, str]) -> ServePlan:
    gateway = gateway_port(env)
    ports = listener_ports(manifests.values(), gateway, env)
    if ports.pages is None:
        raise ValueError("Serve requires the artifacts service for the pages listener")
    origin, _ = pages_origins(env.get("NM_PAGES_ORIGIN", ""))
    return ServePlan(origin, gateway, ports.pages)


def gateway_origin(env: Mapping[str, str]) -> str:
    """The tailnet origin of the Caddy gateway: Serve's HTTPS 443 mapping.

    Serve shares one host on two ports; NM_PAGES_ORIGIN names that host with
    the pages port, so the gateway is the same host on GATEWAY_HTTPS.
    """
    pages, _ = pages_origins(env.get("NM_PAGES_ORIGIN", ""))
    host = pages.removeprefix("https://").rsplit(":", 1)[0]
    # 443 is the https default port, which an origin omits.
    return (
        f"https://{host}" if GATEWAY_HTTPS == 443 else f"https://{host}:{GATEWAY_HTTPS}"
    )


def serve_command(env: Mapping[str, str], *args: str) -> list[str]:
    return [env.get("NM_TAILSCALE") or TAILSCALE, "serve", *args]


def expose(manifests: Mapping[str, Manifest], env: Mapping[str, str]) -> None:
    plan = serve_plan(manifests, env)
    try:
        subprocess.run(serve_command(env, "reset"), check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(
            "Host-wide Serve reset failed; check Serve status before retrying"
        ) from exc
    for name, https, target in plan.mappings():
        try:
            subprocess.run(
                serve_command(env, "--bg", f"--https={https}", target), check=True
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ValueError(
                f"Serve HTTPS {https} ({name}) -> {target} failed; "
                "earlier mappings may still be active; check Serve status before retrying"
            ) from exc
    print("Serve configured on the tailnet: gateway (443), pages (10000)")


def unexpose(env: Mapping[str, str]) -> None:
    subprocess.run(serve_command(env, "reset"), check=True)
    print(
        "Host-wide Serve reset removed all mappings together, including gateway (443) "
        "and pages (10000). bin/nm expose restores both."
    )
