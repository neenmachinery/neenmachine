"""Schedule targets: the scheduler thread hands catalog work to the app's loop."""

import asyncio

from nm_core.errors import SafeError

from .store import Store

REFRESH_TIMEOUT = 900
_gateway = None


def bind(gateway) -> None:
    global _gateway
    _gateway = gateway


def refresh_catalog() -> None:
    gateway = _gateway
    if gateway is None or gateway.loop is None:
        raise SafeError("gateway is not running")
    states = asyncio.run_coroutine_threadsafe(gateway.refresh(), gateway.loop).result(
        REFRESH_TIMEOUT
    )
    # Definition names only: an expanded name holds an account slug.
    failed = sorted(
        {
            f"{name.split('_', 1)[0]}={code}"
            for name, code in states.items()
            if code != "ready"
        }
    )
    if failed:
        raise SafeError(f"catalog kept last good tools for {', '.join(failed)}")


def prune_audit() -> None:
    Store().prune()
