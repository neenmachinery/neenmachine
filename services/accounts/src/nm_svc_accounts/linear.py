"""Linear personal API keys: shape check, one identity query, and the GraphQL
client the hook reconcile uses (`Api`). The key is never logged, returned, or put
in an error."""

from __future__ import annotations

import json
import re
from http.client import HTTPException, HTTPSConnection

from .errors import ImportRefused

SHAPE = re.compile(r"lin_api_[A-Za-z0-9]{32,64}")
# The secret kind the connection's key is sealed as.
KIND = "api_key"
_IDENTITY = "query AccountsIdentity { viewer { id name admin } organization { id name urlKey } }"
_RESPONSE_BYTES = 256 * 1024
_API_RESPONSE_BYTES = 4 * 1024 * 1024


def _post(key: str, document: dict, limit: int) -> tuple[int, bytes]:
    """One GraphQL POST; (status, body up to limit + 1 bytes). Raises OSError or
    HTTPException on a network failure."""
    conn = HTTPSConnection("api.linear.app", timeout=15)
    try:
        conn.request(
            "POST",
            "/graphql",
            json.dumps(document),
            {"Authorization": key, "Content-Type": "application/json"},
        )
        with conn.getresponse() as response:
            return response.status, response.read(limit + 1)
    finally:
        conn.close()


def check_shape(value: str) -> None:
    if not SHAPE.fullmatch(value):
        raise ImportRefused("invalid_shape")


def identify(key: str) -> dict:
    """Return the connection metadata the key reaches; never the key or a raw body."""
    try:
        status, body = _post(key, {"query": _IDENTITY}, _RESPONSE_BYTES)
    except OSError, HTTPException:
        raise ImportRefused("verify_failed") from None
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
            raise TypeError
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


class ApiError(Exception):
    """A Linear GraphQL call that did not succeed; `status` is 0 for a network
    error and 200 for a GraphQL error. Carries no body text or key."""

    def __init__(self, status: int) -> None:
        super().__init__(f"Linear API error {status}")
        self.status = status


class Api:
    """Linear GraphQL as the connection's key. The key stays in this object."""

    def __init__(self, key: str) -> None:
        self._key = key

    def __repr__(self) -> str:
        return "Api(<redacted>)"

    def query(self, document: str, **variables) -> dict:
        """The `data` of one query or mutation. Raises ApiError."""
        try:
            status, raw = _post(
                self._key,
                {"query": document, "variables": variables},
                _API_RESPONSE_BYTES,
            )
        except OSError, HTTPException:
            raise ApiError(0) from None
        if status != 200 or len(raw) > _API_RESPONSE_BYTES:
            raise ApiError(status)
        try:
            payload = json.loads(raw)
            data = payload.get("data")
        except ValueError, RecursionError, AttributeError:
            raise ApiError(status) from None
        if payload.get("errors") or not isinstance(data, dict):
            raise ApiError(status)
        return data

    def nodes(self, document: str, name: str, *, pages: int = 20) -> list:
        """Every node of a connection field `name(first, after)`, at most `pages`."""
        found: list = []
        after = None
        for _ in range(pages):
            page = self.query(document, after=after).get(name)
            try:
                nodes, info = page["nodes"], page["pageInfo"]
                found += [node for node in nodes if isinstance(node, dict)]
                if not info["hasNextPage"]:
                    return found
                after = info["endCursor"]
            except KeyError, TypeError:
                raise ApiError(200) from None
            if not isinstance(after, str) or not after:
                raise ApiError(200)
        raise ApiError(200)  # more pages than we read: never act on a partial list
