"""A scratch Caddy gateway for tests and checks, isolated from the live gateway."""

import os
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from nm_core.manifest import LOOPBACK, Manifest

from .render import caddyfile


@dataclass(frozen=True)
class ScratchGateway:
    port: int
    pages_port: int
    log: Path


def _free_ports(count: int) -> list[int]:
    sockets = [socket.socket() for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind((LOOPBACK, 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


@contextmanager
def scratch_gateway(manifests: list[Manifest], root: Path) -> Iterator[ScratchGateway]:
    """Run Caddy for manifests on free loopback ports, serving root/web/dist.

    The rendered config binds 127.0.0.1. Caddy's config, XDG state, and log stay
    under root, so it never writes the user's Caddy autosave. Its admin API is off:
    this process stops Caddy by pid, never with `caddy reload` or `caddy stop`.
    """
    port, pages_port = _free_ports(2)
    env = os.environ | {
        "NM_CADDY_ADMIN_PORT": "off",
        "NM_LOG_DIR": str(root),
        "NM_PAGES_PORT": str(pages_port),
        "XDG_CONFIG_HOME": str(root / "caddy-config"),
        "XDG_DATA_HOME": str(root / "caddy-data"),
    }
    config = root / "Caddyfile"
    config.write_text(caddyfile(manifests, port, root, environ=env))
    log, captured = root / "caddy.log", root / "caddy.err.log"
    with (
        captured.open("wb") as output,
        subprocess.Popen(
            ["caddy", "run", "--config", str(config), "--adapter", "caddyfile"],
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        ) as caddy,
    ):
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    socket.create_connection((LOOPBACK, port), timeout=1).close()
                    break
                except ConnectionRefusedError:
                    if caddy.poll() is not None or time.monotonic() >= deadline:
                        raise AssertionError(captured.read_text()) from None
                    time.sleep(0.05)
            yield ScratchGateway(port, pages_port, log)
        finally:
            caddy.terminate()
            try:
                caddy.wait(timeout=3)
            except subprocess.TimeoutExpired:
                caddy.kill()
                caddy.wait(timeout=3)
