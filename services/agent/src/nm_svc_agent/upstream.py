"""Loopback HTTP to a neenmachine service's API, with bounded results."""

import json
from http.client import HTTPConnection

from nm_core.manifest import LOOPBACK

MAX_UPSTREAM = 2**20


class UpstreamTooLarge(ValueError):
    pass


def request(manifest, method, path, payload=None, *, author=False):
    """Return (status, JSON value); raise on an oversized or invalid 2xx result."""
    headers = {"X-Neenmachine-Author": "agent"} if author else {}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    conn = HTTPConnection(LOOPBACK, manifest.port, timeout=3)
    try:
        conn.request(
            method,
            f"{manifest.route}/api{path}",
            json.dumps(payload) if payload is not None else None,
            headers,
        )
        with conn.getresponse() as response:
            raw = response.read(MAX_UPSTREAM + 1)
            if len(raw) > MAX_UPSTREAM:
                raise UpstreamTooLarge
            try:
                return response.status, json.loads(raw) if raw else {}
            except ValueError:
                if 200 <= response.status < 300:
                    raise
                return response.status, {}
    finally:
        conn.close()
