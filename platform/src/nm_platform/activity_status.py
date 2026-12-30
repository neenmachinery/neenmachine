"""Read the activity webhook listener's state for `bin/nm doctor`.

Names, states, counts, and ages only: the reply holds no secret, URL, or payload.
"""

import json
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException

from nm_core.manifest import LOOPBACK


def read(port: int) -> dict | None:
    connection = HTTPConnection(LOOPBACK, port, timeout=2)
    try:
        connection.request("GET", "/activity/api/webhooks")
        response = connection.getresponse()
        if response.status == 200:
            result = json.loads(response.read(65536))
            if isinstance(result, dict):
                return result
    except OSError, HTTPException, ValueError:
        pass
    finally:
        connection.close()
    return None


def _age(stamp: object, now: datetime) -> str:
    try:
        seconds = (now - datetime.fromisoformat(str(stamp))).total_seconds()
    except ValueError:
        return "never"
    if seconds < 120:
        return f"{max(int(seconds), 0)} s ago"
    if seconds < 7200:
        return f"{int(seconds // 60)} min ago"
    return f"{int(seconds // 3600)} h ago"


def checks(status: dict, now: datetime | None = None) -> list[tuple[str, bool, str]]:
    """(subject, good, text): the listener must listen; each path and the counts
    by reason are informational."""
    now = now or datetime.now(UTC)
    state = str(status.get("listener"))[:32]
    result = [("activity webhook listener", state == "listening", state)]
    paths = status.get("paths") if isinstance(status.get("paths"), dict) else {}
    for path, info in sorted(paths.items()):
        if not isinstance(info, dict):
            continue
        name = str(path).rsplit("/", 1)[-1][:32]
        secret = str(info.get("secret"))[:32]
        last = _age(info.get("last_verified_at"), now)
        result.append(
            (f"activity webhook {name}", True, f"secret {secret}, last verified {last}")
        )
    counts = status.get("counts") if isinstance(status.get("counts"), dict) else {}
    text = ", ".join(
        f"{str(reason)[:32]} {count}"
        for reason, count in sorted(counts.items())
        if type(count) is int
    )
    result.append(("activity webhook counts", True, text or "none"))
    return result
