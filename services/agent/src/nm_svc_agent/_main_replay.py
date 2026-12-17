"""Decode the durable Z2 history that can establish main-thread reply ownership."""

import json
import re

from .main_thread import ReplayTurn, ThreadInvariant

Z2_CLAIM = "notification_context_claimed"


def z2_work(session, value):
    if not isinstance(value, dict) or set(value) != {"kind", "id"}:
        raise ValueError("invalid work")
    kind, id = value["kind"], value["id"]
    if isinstance(id, str):
        if kind == "background_task" and re.fullmatch(r"task-[0-9a-f]{12}", id):
            return kind, id
        if (
            kind == "child_run"
            and len(id.encode()) <= 256
            and id.startswith(session)
            and re.fullmatch(r"(?::[1-9][0-9]*){1,64}", id[len(session) :])
        ):
            return kind, id
    raise ValueError("invalid work")


def z2_context(context_value):
    if not isinstance(context_value, dict) or not {"data"} <= set(context_value) <= {
        "data",
        "label",
    }:
        raise ValueError("invalid context keys")
    if "label" in context_value:
        label = context_value["label"]
        if (
            not isinstance(label, str)
            or not 1 <= len(label) <= 80
            or not label.isprintable()
        ):
            raise ValueError("invalid context label")
    count = 0

    def visit(node, depth):
        nonlocal count
        count += 1
        if count > 256:
            raise ValueError("context count")
        if type(node) is dict or type(node) is list:
            if depth == 8:
                raise ValueError("context depth")
            if type(node) is dict:
                for key, value in node.items():
                    if type(key) is not str or len(key.encode()) > 128:
                        raise ValueError("invalid context key")
                    visit(key, depth + 1)
                    visit(value, depth + 1)
            else:
                for value in node:
                    visit(value, depth + 1)
        elif type(node) is str:
            if len(node.encode()) > 4096:
                raise ValueError("context string too large")
        elif node is not None and type(node) not in (bool, int, float):
            raise ValueError("invalid context value")

    visit(context_value["data"], 0)
    encoded = json.dumps(
        context_value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(encoded.encode()) > 16384:
        raise ValueError("context too large")
    return encoded


def _z2_claims(session, data):
    """A malformed claim never contributes a route, even partially."""
    try:
        if (
            set(data) != {"items"}
            or not isinstance(data["items"], list)
            or not data["items"]
        ):
            return ()
        items = []
        for item in data["items"]:
            if set(item) != {"correlation_key", "work"}:
                return ()
            cause = item["correlation_key"]
            if (
                not isinstance(cause, str)
                or not cause
                or not cause.isprintable()
                or len(cause.encode()) > 256
            ):
                return ()
            items.append((cause, *z2_work(session, item["work"])))
        return tuple(items) if len({item[1:] for item in items}) == len(items) else ()
    except TypeError, ValueError, KeyError:
        return ()


def _correlated_claims(claims, wakes):
    # A partial claim can never establish a route, even if every item is known.
    if len(claims) != 1 or not wakes or not isinstance(wakes[0], list):
        return ()
    kinds = {"child_run": "agent_completion", "background_task": "task_exited"}
    try:
        ids = [item["notification_id"] for item in wakes[0]]
        if (
            all(isinstance(id, str) and id for id in ids)
            and len(set(ids)) == len(ids)
            and sorted(item["kind"] for item in wakes[0])
            == sorted(kinds[kind] for _, kind, _ in claims[0])
        ):
            return claims[0]
    except TypeError, KeyError:
        pass
    return ()


def _read_turn(session, segment, end):
    if end["reason"] not in ("completed", "error", "user_stop", "disconnect"):
        raise ThreadInvariant("invalid durable terminal")
    turn_id = end["turn_id"]
    if not isinstance(turn_id, str) or not turn_id:
        raise ThreadInvariant("invalid durable turn identity")
    deliveries, replies, claims, wakes = [], [], [], []
    unowned_input = False
    for index, entry in enumerate(segment):
        event = entry.get("event")
        if event == "turn_start":
            if entry["data"]["turn_id"] != turn_id:
                raise ThreadInvariant("history wake/terminal mismatch")
            wakes.append(entry["data"]["cause"])
        if event == Z2_CLAIM:
            attached = (
                index > 0 and entry["id"] == segment[index - 1]["id"] + ":" + Z2_CLAIM
            )
            claims.append(_z2_claims(session, entry.get("data")) if attached else ())
        if entry.get("role") == "user":
            if entry.get("delivery_id") is None:
                unowned_input = True
            else:
                deliveries.append(entry["delivery_id"])
        if entry.get("role") == "assistant":
            text = "\n".join(
                part["text"] for part in entry["content"] if part["type"] == "text"
            )
            if text:
                replies.append((entry["id"], text))
    if len(deliveries) > 1 or len(wakes) > 1 or (wakes and deliveries):
        raise ThreadInvariant("ambiguous turn ownership")
    return ReplayTurn(
        turn_id,
        end["reason"],
        deliveries[0] if deliveries else None,
        tuple(replies),
        _correlated_claims(claims, wakes),
        bool(wakes or claims or unowned_input),
    )


def completed_turns(session, rows, cursor):
    """Advance only past committed terminals, retaining incomplete ownership evidence."""
    turns, segment = [], []
    for row in rows:
        if row.get("event") == "served_turn_end":
            turns.append((_read_turn(session, segment, row["data"]), segment))
            cursor = row["id"]
            segment = []
        else:
            segment.append(row)
    incomplete = any(
        row.get("delivery_id")
        or row.get("role") == "assistant"
        or row.get("event") in ("turn_start", Z2_CLAIM)
        for row in segment
    )
    return turns, cursor, segment, incomplete
