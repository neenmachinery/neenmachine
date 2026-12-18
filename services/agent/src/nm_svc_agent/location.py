"""The user's current location, read on demand from the Find My share with the
Linq line (NM-257, `location.current`).

The user shares their location with the line from Find My inside the Messages
conversation. Each read lists the direct chats with the one allowed sender and
reads `GET /v3/chats/{chatId}/location` (Linq docs, guides/location-sharing):
`{"success": true, "data": FeatureCollection}`, one Point feature per sharer,
coordinates `[longitude, latitude]`, and `properties` `handle`, optional
`address`, `locality`, and `updated_at`. An empty `features` list means no share
or no fix yet.

Nothing is stored: every read asks Linq again, so no location reaches a file,
`agent.db`, or a backup. The client is GET-only twice over: a Linq client built
with `allow_send=False`, on a transport that refuses any other method. Logs carry
the outcome and age only, never a coordinate, place, address, or chat id.
"""

import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from math import isfinite
from urllib.parse import quote

from .imessage import (
    Config,
    ConfigError,
    Linq,
    LinqError,
    SendDisabled,
    Transport,
    _https,
    direct_chat,
    normalize_handle,
    parse_time,
)

MAX_CHATS = 5  # direct chats read per call; normally there is one
MAX_TEXT = 300  # characters of a locality or address

_LOG = logging.getLogger("nm_core.agent.location")


def _get_only(transport: Transport) -> Transport:
    def send(method, target, body, headers):
        if method != "GET" or body is not None:
            raise SendDisabled("the location client is GET-only")
        return transport(method, target, body, headers)

    return send


class _Client(Linq):
    def chat_location(self, chat_id: str) -> dict:
        return self._request(
            "GET", "location", f"/chats/{quote(chat_id, safe='')}/location"
        )


def current(
    *,
    environ: Mapping[str, str] | None = None,
    transport: Transport = _https,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict:
    """The freshest fix of the allowed sender, `{"none": True, "reason": ...}`
    without one, or `{"error": ...}` when Linq cannot be read."""
    try:
        config = Config.from_env(environ)
    except ConfigError:
        _LOG.warning("location read failed reason=not_configured")
        return {"error": "location_not_configured"}
    client = _Client(config, transport=_get_only(transport), allow_send=False)
    try:
        chats = [
            chat_id
            for chat_id in (
                direct_chat(record, config.line, config.allowlist)
                for record in client.list_chats()
            )
            if chat_id
        ]
        if not chats:
            _LOG.info("location read result=none reason=no_chat")
            return {"none": True, "reason": "no direct chat with the user yet"}
        fixes = [
            fix
            for chat_id in chats[:MAX_CHATS]
            if (fix := parse(client.chat_location(chat_id), config.sender))
        ]
    except LinqError as error:
        _LOG.warning("location read failed reason=%s", error.reason)
        return {"error": "linq_unavailable"}
    finally:
        client.close()
    if not fixes:
        _LOG.info("location read result=none reason=no_share")
        return {
            "none": True,
            "reason": "the user is not sharing their location with the line, or "
            "it has no fix yet; ask them to share it from Find My inside the "
            "Messages conversation",
        }
    floor = datetime.min.replace(tzinfo=UTC)
    at, lat, lon, locality, address = max(fixes, key=lambda f: f[0] or floor)
    age = None if at is None else max(0, round((now() - at).total_seconds()))
    _LOG.info("location read result=fix age_s=%s", age)
    return {
        "age_s": age,
        "lat": round(lat, 3),
        "lon": round(lon, 3),
        "locality": locality,
        "address": address,
    }


def parse(body: object, sender: str):
    """The sender's fix in one location response: (updated_at or None, lat, lon,
    locality, address), or None when the sender has no feature. A response that
    breaks the documented shape raises LinqError("malformed")."""
    data = body.get("data") if isinstance(body, dict) else None
    if (
        body.get("success") is not True
        or not isinstance(data, dict)
        or data.get("type") != "FeatureCollection"
        or not isinstance(data.get("features"), list)
    ):
        raise LinqError("malformed")
    found = None
    for feature in data["features"]:
        fix = _feature(feature)
        if fix[0] == sender:
            found = fix[1:]
    return found


def _feature(feature):
    if not isinstance(feature, dict) or feature.get("type") != "Feature":
        raise LinqError("malformed")
    geometry, properties = feature.get("geometry"), feature.get("properties")
    if not isinstance(geometry, dict) or not isinstance(properties, dict):
        raise LinqError("malformed")
    point = geometry.get("coordinates")
    if (
        geometry.get("type") != "Point"
        or not isinstance(point, list)
        or len(point) not in (2, 3)  # GeoJSON allows an altitude
        or not all(_number(v) for v in point)
    ):
        raise LinqError("malformed")
    lon, lat = float(point[0]), float(point[1])
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise LinqError("malformed")
    handle = normalize_handle(properties.get("handle"))
    if handle is None:
        raise LinqError("malformed")
    stamp = properties.get("updated_at")
    at = None if stamp is None else parse_time(stamp)
    if stamp is not None and at is None:
        raise LinqError("malformed")
    return (
        handle,
        at,
        lat,
        lon,
        _text(properties, "locality"),
        _text(properties, "address"),
    )


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def _text(properties, name):
    value = properties.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise LinqError("malformed")
    value = " ".join(value.split())[:MAX_TEXT]
    return value or None
