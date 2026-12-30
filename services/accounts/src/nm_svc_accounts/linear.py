"""Linear personal API keys: shape check and one identity query (GET-only in effect)."""

from __future__ import annotations

import json
import re
from http.client import HTTPException, HTTPSConnection

from .errors import ImportRefused

SHAPE = re.compile(r"lin_api_[A-Za-z0-9]{32,64}")
_IDENTITY = "query AccountsIdentity { viewer { id name admin } organization { id name urlKey } }"
_RESPONSE_BYTES = 256 * 1024


def check_shape(value: str) -> None:
    if not SHAPE.fullmatch(value):
        raise ImportRefused("invalid_shape")


def identify(key: str) -> dict:
    """Return the connection metadata the key reaches; never the key or a raw body."""
    conn = HTTPSConnection("api.linear.app", timeout=15)
    try:
        conn.request(
            "POST",
            "/graphql",
            json.dumps({"query": _IDENTITY}),
            {"Authorization": key, "Content-Type": "application/json"},
        )
        with conn.getresponse() as response:
            status, body = response.status, response.read(_RESPONSE_BYTES + 1)
    except OSError, HTTPException:
        raise ImportRefused("verify_failed") from None
    finally:
        conn.close()
    if status in (400, 401, 403):
        raise ImportRefused("rejected")
    try:
        if status != 200 or len(body) > _RESPONSE_BYTES:
            raise ValueError
        data = json.loads(body)["data"]
        viewer, organization = data["viewer"], data["organization"]
        fields = (
            viewer["id"],
            viewer["name"],
            organization["id"],
            organization["name"],
            organization["urlKey"],
        )
        if not all(isinstance(field, str) and field for field in fields):
            raise ValueError
        if not isinstance(viewer["admin"], bool):
            raise ValueError
    except ValueError, KeyError, TypeError, RecursionError:
        raise ImportRefused("verify_failed") from None
    return {
        "account": organization["urlKey"],
        "account_id": organization["id"],
        "identity": {
            "user": viewer["name"],
            "user_id": viewer["id"],
            "admin": viewer["admin"],
            "workspace": organization["name"],
        },
        "scopes": [],
    }
