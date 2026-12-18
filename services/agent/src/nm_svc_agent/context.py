"""Resolve a page ref into bounded, data-only fields from a fixed loopback GET."""

import json
import re
from http.client import HTTPConnection, HTTPException
from typing import Literal

from nm_core.manifest import LOOPBACK
from pydantic import BaseModel, ConfigDict, field_validator

from .upstream import MAX_UPSTREAM

FEATURE = "send_host_context"
MAX_BYTES = 16_384
_HEX = r"[0-9a-f]{32}"
_NUMBER = r"[1-9][0-9]{0,18}"


class ContextRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["ticket", "artifact", "page", "board", "activity"]
    id: str

    @field_validator("id")
    @classmethod
    def domain_id(cls, value, info):
        kind = info.data.get("kind")
        pattern = {"ticket": rf"[A-Z][A-Z0-9]{{1,9}}-{_NUMBER}", "activity": _NUMBER}
        if not re.fullmatch(pattern.get(kind, _HEX), value) or (
            kind in {"activity", "ticket"} and int(value.rsplit("-", 1)[-1]) >= 2**63
        ):
            raise ValueError("Invalid context id.")
        return value


class ContextError(Exception):
    def __init__(self, status, code, detail):
        self.status, self.code, self.detail = status, code, detail


def invalid():
    return ContextError(422, "context_invalid", "Invalid page context.")


def too_large():
    return ContextError(
        413, "context_too_large", "Page context exceeds the size limit."
    )


def missing():
    return ContextError(404, "context_not_found", "Page context was not found.")


# Only these top-level domain fields can enter the model. Never copy a domain object.
_ROUTES = {
    "ticket": ("tasks", "/tickets/{id}", {"title": 200, "status": 32, "body": 3000}),
    "artifact": ("artifacts", "/files/{id}", {"name": 200, "mime": 100, "size": 0}),
    "page": ("artifacts", "/pages/{id}", {"title": 200, "subtitle": 500, "version": 0}),
    "board": ("board", "/boards/{id}/read", {"title": 200, "revision": 0}),
    "activity": (
        "activity",
        "/events/{id}/detail",
        {"title": 200, "kind": 64, "occurred_at": 64},
    ),
}


def resolve(manifests, ref):
    service, path, fields = _ROUTES[ref.kind]
    manifest = manifests[service]
    connection = HTTPConnection(LOOPBACK, manifest.port, timeout=2)
    try:
        connection.request("GET", manifest.route + "/api" + path.format(id=ref.id))
        with connection.getresponse() as response:
            if response.status in (404, 410):
                raise missing()
            if response.status != 200:
                raise OSError
            raw = response.read(MAX_UPSTREAM + 1)
        if len(raw) > MAX_UPSTREAM:
            raise too_large()
        value = json.loads(raw)
    except OSError, HTTPException, ValueError, RecursionError:
        raise ContextError(503, "unavailable", "Page context is unavailable.") from None
    finally:
        connection.close()

    if ref.kind == "activity" and isinstance(value, dict):
        value = value.get("event")
    id_field = "key" if ref.kind == "ticket" else "id"
    expected_id = int(ref.id) if ref.kind == "activity" else ref.id
    if (
        not isinstance(value, dict)
        or type(value.get(id_field)) is not type(expected_id)
        or value[id_field] != expected_id
        or value.get("deleted_at") is not None
    ):
        raise missing()
    snapshot = {}
    for field, limit in fields.items():
        item = value.get(field)
        if limit and isinstance(item, str):
            snapshot[field] = item[:limit]
        elif not limit and type(item) is int and 0 <= item < 2**63:
            snapshot[field] = item
    title = snapshot.get("title", snapshot.get("name", ""))
    title = " ".join("".join(c if c.isprintable() else " " for c in title).split())
    label = (
        f"{ref.id} {title}" if ref.kind == "ticket" else title
    ) or f"{ref.kind} {ref.id}"
    payload = {
        "data": snapshot | ref.model_dump(),
        "label": label.strip()[:80].rstrip(),
    }
    try:
        size = len(
            json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        )
    except UnicodeError:
        raise invalid() from None
    if size > MAX_BYTES:
        raise too_large()
    return payload
