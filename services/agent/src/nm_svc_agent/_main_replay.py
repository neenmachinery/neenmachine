"""Private replay decoder for the main-thread runner."""

import json
import re

from .main_thread import ReplayTurn, ThreadInvariant

ASSOCIATED = "notification_context_associated"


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


def notification_id(source):
    if not isinstance(source, dict) or set(source) != {"notification_id"}:
        raise ValueError("invalid notification source")
    identity = source["notification_id"]
    if not isinstance(identity, str) or not identity or not identity.isprintable():
        raise ValueError("invalid notification ID")
    return identity


def association_items(session, data):
    # Retain identifiable sources from a malformed batch, but invalidate them all.
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}
    valid = set(data) == {"items"} and 1 <= len(items) <= 256
    found = {}
    for item in items:
        try:
            source = notification_id(item["source"])
        except KeyError, TypeError, ValueError:
            valid = False
            # Extra keys still identify which otherwise valid proof to reject.
            raw = item.get("source") if isinstance(item, dict) else None
            source = raw.get("notification_id") if isinstance(raw, dict) else None
            if not isinstance(source, str) or not source:
                continue
        try:
            cause = item["correlation_key"]
            if (
                set(item) != {"correlation_key", "work", "source"}
                or not isinstance(cause, str)
                or not cause
                or not cause.isprintable()
                or len(cause.encode()) > 256
            ):
                raise ValueError
            proof = (cause, *z2_work(session, item["work"]))
        except KeyError, TypeError, ValueError:
            proof = None
            valid = False
        if found.setdefault(source, proof) != proof:
            found[source] = None
            valid = False
    return found if valid else dict.fromkeys(found)


def _branch_associations(session, rows, live):
    found = {}
    for row in rows:
        if row.get("event") != ASSOCIATED:
            continue
        for source, proof in association_items(session, row.get("data")).items():
            # Registration and ack owners can be invisible on the public wire;
            # the derived system row carries their immutable owner-row identity.
            key = (session, source)
            if (
                row.get("role") != "system"
                or not row["id"].endswith(":" + ASSOCIATED)
                or row["id"] == ":" + ASSOCIATED
                or row.get("session_id", session) != session
                or key in found
                or live.get(key, proof) != proof
            ):
                proof = None
            found[key] = proof
    # One registration can be consumed only once. Reject all competing
    # sources before any turn can claim the durable local cause.
    by_work = {}
    for key, proof in found.items():
        if proof is not None:
            by_work.setdefault(proof[1:], []).append(key)
    for keys in by_work.values():
        if len(keys) > 1:
            for key in keys:
                found[key] = None
    return found


_KINDS = {"child_run": "agent_completion", "background_task": "task_exited"}


def _turn_associations(session, segment, end, proofs, ambiguous):
    # The active history's public notification rows link sources to this turn.
    # Optional turn_start evidence must agree, but cannot substitute for a source row.
    sources = {}
    starts = []
    for row in segment:
        if "notification" in row:
            data = row["notification"]
            if (
                not isinstance(data, dict)
                or row.get("session_id", session) != session
                or row.get("role") != "system"
                or row["id"] in sources
                or row["id"] in ambiguous
            ):
                return ()
            sources[row["id"]] = data.get("kind", "agent_completion")
        if row.get("event") == "turn_start":
            starts.append(row)
    if starts:
        try:
            (start,) = starts
            cause = start["data"]["cause"]
            if start["data"]["turn_id"] != end or not isinstance(cause, list):
                return ()
            evidence = {item["notification_id"]: item["kind"] for item in cause}
            if len(cause) != len(evidence) or evidence != sources:
                return ()
        except KeyError, ValueError, TypeError:
            return ()
    associations = []
    for source, kind in sources.items():
        proof = proofs.get((session, source))
        if not proof or _KINDS[proof[1]] != kind:
            return ()
        associations.append((source, *proof))
    return tuple(associations)


def _read_turn(session, segment, end, proofs, ambiguous):
    if end["reason"] not in ("completed", "error", "user_stop", "disconnect"):
        raise ThreadInvariant("invalid durable terminal")
    turn_id = end["turn_id"]
    if not isinstance(turn_id, str) or not turn_id:
        raise ThreadInvariant("invalid durable turn identity")
    deliveries, replies = [], []
    starts = notified = unowned_input = False
    for entry in segment:
        if entry.get("event") == "turn_start":
            data = entry.get("data")
            if not isinstance(data, dict) or data.get("turn_id") != turn_id:
                raise ThreadInvariant("history wake/terminal mismatch")
            starts = True
        # An unsettled notification is projected at its append position, so a
        # completion during a foreground turn lands in that turn's segment.
        notified |= "notification" in entry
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
    if len(deliveries) > 1 or (starts and deliveries):
        raise ThreadInvariant("ambiguous turn ownership")
    return ReplayTurn(
        turn_id,
        end["reason"],
        deliveries[0] if deliveries else None,
        tuple(replies),
        ()
        if deliveries
        else _turn_associations(session, segment, turn_id, proofs, ambiguous),
        # A delivery owns its turn; notification cards are wake evidence only without one.
        unowned_input or (not deliveries and (starts or notified)),
    )


def completed_turns(session, rows, cursor, live):
    """Resolve association ownership branch-globally before projecting terminals."""
    proofs = _branch_associations(session, rows, live)
    seen, ambiguous = set(), set()
    for row in rows:
        if "notification" in row:
            if row["id"] in seen:
                ambiguous.add(row["id"])
            seen.add(row["id"])
    # Only new foreground terminals need delivery/approval effects. Historical
    # wakes are reconsidered because a late owner can be appended after their cursor.
    past_cursor = not any(row["id"] == cursor for row in rows)
    turns, segment, cursor_after = [], [], None
    for row in rows:
        if row.get("event") == "served_turn_end":
            turn = _read_turn(session, segment, row["data"], proofs, ambiguous)
            if past_cursor or (not turn.delivery_id and turn.associations):
                turns.append((turn, segment))
            past_cursor |= row["id"] == cursor
            cursor_after = row["id"]
            segment = []
        else:
            segment.append(row)
    incomplete = any(
        row.get("delivery_id")
        or row.get("role") == "assistant"
        or row.get("event") == "turn_start"
        for row in segment
    )
    return turns, cursor_after, segment, incomplete
