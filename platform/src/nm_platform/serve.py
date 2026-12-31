"""The deploy checkout's one device-wide Serve lifecycle."""

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NamedTuple

from nm_core.manifest import LOOPBACK, Manifest
from nm_core.pages import pages_origins
from nm_core.webhooks import WEBHOOK_HTTPS

from .ports import (
    GATEWAY_HTTPS,
    PAGES_HTTPS,
    ZETA_WEB_HTTPS,
    gateway_port,
    listener_ports,
)

TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


class ServeMapping(NamedTuple):
    name: str
    https: int
    path: str
    target: str
    funnel: bool


def webhook_name(path: str) -> str:
    """The short name of a public webhook path: `/webhooks/linq` is `linq`."""
    return path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class ServePlan:
    pages_origin: str
    gateway: int
    pages: int
    # The zeta web client's loopback port: a tailnet mapping only when set.
    zeta_web: int | None
    # Each public webhook path (nm_core.webhooks) whose owner exists, and the
    # port of the owner's loopback listener.
    webhooks: tuple[tuple[str, int], ...]

    def mappings(self) -> tuple[ServeMapping, ...]:
        """Tailnet gateway, pages, and the optional zeta web client, then one
        public Funnel mapping per webhook."""
        tailnet = tuple(
            ServeMapping(name, https, "/", f"http://{LOOPBACK}:{local}", False)
            for name, https, local in (
                ("gateway", GATEWAY_HTTPS, self.gateway),
                ("pages", PAGES_HTTPS, self.pages),
                ("zeta web", ZETA_WEB_HTTPS, self.zeta_web),
            )
            if local is not None
        )
        # Serve strips the mount from the request path and appends the rest to
        # the target's path, so the target names the path again: the listener
        # receives exactly the public path.
        public = tuple(
            ServeMapping(
                f"{webhook_name(path)} webhook",
                WEBHOOK_HTTPS,
                path,
                f"http://{LOOPBACK}:{port}{path}",
                True,
            )
            for path, port in self.webhooks
        )
        return (*tailnet, *public)


def serve_plan(manifests: Mapping[str, Manifest], env: Mapping[str, str]) -> ServePlan:
    gateway = gateway_port(env)
    ports = listener_ports(manifests.values(), gateway, env)
    if ports.pages is None:
        raise ValueError("Serve requires the artifacts service for the pages listener")
    origin, _ = pages_origins(env.get("NM_PAGES_ORIGIN", ""))
    return ServePlan(origin, gateway, ports.pages, ports.zeta_web, ports.webhooks)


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


def serve_command(env: Mapping[str, str], *args: str, verb: str = "serve") -> list[str]:
    return [env.get("NM_TAILSCALE") or TAILSCALE, verb, *args]


def expose(manifests: Mapping[str, Manifest], env: Mapping[str, str]) -> None:
    plan = serve_plan(manifests, env)
    try:
        subprocess.run(serve_command(env, "reset"), check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(
            "Host-wide Serve reset failed; check Serve status before retrying"
        ) from exc
    for mapping in plan.mappings():
        mount = () if mapping.path == "/" else (f"--set-path={mapping.path}",)
        verb, where = (
            ("funnel", f" {mapping.path}") if mapping.funnel else ("serve", "")
        )
        try:
            subprocess.run(
                serve_command(
                    env,
                    "--bg",
                    f"--https={mapping.https}",
                    *mount,
                    mapping.target,
                    verb=verb,
                ),
                check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ValueError(
                f"{verb.capitalize()} HTTPS {mapping.https}{where} ({mapping.name}) "
                f"-> {mapping.target} failed; earlier mappings may still be active; "
                "check Serve status before retrying"
            ) from exc
    print("Serve configured on the tailnet: gateway (443), pages (10000)")
    if plan.zeta_web is not None:
        print(f"Serve configured on the tailnet: zeta web ({ZETA_WEB_HTTPS})")
    if plan.webhooks:
        paths = ", ".join(path for path, _ in plan.webhooks)
        print(f"Funnel configured publicly on {WEBHOOK_HTTPS}: {paths}")


def unexpose(env: Mapping[str, str]) -> None:
    subprocess.run(serve_command(env, "reset"), check=True)
    print(
        "Host-wide Serve reset removed all mappings together, including gateway (443), "
        f"pages (10000), the zeta web client ({ZETA_WEB_HTTPS}) when configured, "
        f"and the public webhook Funnel ({WEBHOOK_HTTPS}). "
        "bin/nm expose restores them."
    )
