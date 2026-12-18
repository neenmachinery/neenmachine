"""Private replay decoder for the main-thread runner."""

import json
import re
from dataclasses import dataclass

from .main_thread import ReplayTurn, ThreadInvariant
from .steps import MAX_STEP_ROWS, Call, Reasoning, thinking_text

ASSOCIATED = "notification_context_associated"
# zeta 6074db7 HISTORY_GROUP_TRUNCATED (server/handlers/history_projection.py:70)
HISTORY_GROUP_TRUNCATED = "[history group too large; truncated]"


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


@dataclass(frozen=True, slots=True)
class Owner:
    """Who owns one part of a history segment, and the rows it owns."""

    kind: str  # "delivery", "interrupted", "wake", or "empty"
    delivery_id: str | None = None
    turn_id: str | None = None
    starts: tuple = ()  # the wake's own turn_start rows
    cards: tuple = ()  # every notification card in the part
    replies: tuple[tuple[str, str], ...] = ()
    steps: tuple[Call | Reasoning, ...] = ()  # ReplayTurn.steps


def classify_segment(segment, turn_id, active, idle):
    """The single owner of turn-ownership classification (zeta 2ba8680).

    `segment` is the rows after the previous served_turn_end; `turn_id` is its
    own terminal's id, or None for the open tail; `active` is the delivery id
    of the local active event; `idle` is zeta's status for the open tail.
    Returns (rows, Owner) parts in history order: the last part owns the
    terminal (or the open tail); an "interrupted" part is a delivery that a
    crash ended without a terminal.

    A delivery input owns its turn: cards, system staged context, and user
    rows without delivery_id do not change that. A turn_start for another
    turn before the input is an abandoned wake (cancelled by a send before
    its publish, or crashed): zeta never writes its terminal, so it is no
    evidence and its sources stay uncorrelated unless a later wake consumes
    them. A hard crash writes no terminal for a delivery either, and after
    restart zeta can start a wake or accept the next send; that later opener
    ends the crashed delivery's part. zeta commits served_turn_end before it
    reports idle, so an idle open-tail delivery crashed too; one that is no
    longer active was already settled as interrupted.

    zeta appends a delivery's acceptance (delivery_tool_policy_changed) and
    then its input at the next seq, so a later delivery's part starts at its
    acceptance row: the interrupted part before it never holds that policy.

    Fidelity rows (session_history_fidelity) never open or end a part. A
    delivered steer is a tagged user row plus its steer delivery_status row:
    it is input to the part it lands in, or, as a steer-started successor
    turn, an unowned wake (transcript only). Tool-use and tool-result rows,
    with their image stubs, are the part's bounded tool rows; a malformed
    one fails the whole segment closed. zeta's documented truncation marker
    can leave a result without its call: that result is skipped.
    """
    steered = _steered(segment)
    parts = []
    while (opened := next(_inputs(segment, steered), None)) is not None:
        later = _next_opener(segment, opened, turn_id, active, steered)
        if (
            later is not None
            and _is_input(segment[later], steered)
            and segment[later - 1].get("event") == "delivery_tool_policy_changed"
        ):
            later -= 1
        rows = segment[:later]
        interrupted = later is not None or (
            turn_id is None and (idle or rows[opened]["delivery_id"] != active)
        )
        parts.append((rows, _delivery_owner(rows, opened, interrupted)))
        if later is None:
            return tuple(parts)
        segment = segment[later:]
    parts.append((segment, _wake_owner(segment, turn_id)))
    return tuple(parts)


def _is_input(row, steered):
    return (
        row.get("role") == "user"
        and row.get("delivery_id") is not None
        and row["delivery_id"] not in steered
    )


def _inputs(rows, steered, start=0):
    for i in range(start, len(rows)):
        if _is_input(rows[i], steered):
            yield i


def _steered(rows):
    """Delivery ids of steers delivered in these rows; validates steer rows."""
    steered = set()
    for row in rows:
        if row.get("event") != "delivery_status":
            continue
        identity = row.get("delivery_id")
        if (
            row.get("role") != "system"
            or row.get("method") != "steer"
            or row.get("status") not in ("delivered", "dropped")
            or not isinstance(identity, str)
            or not identity
        ):
            raise ThreadInvariant("invalid steer row")
        if row["status"] == "delivered":
            steered.add(identity)
    return steered


def _next_opener(segment, opened, turn_id, active, steered):
    """The index of the first opener after the input at `opened`, or None."""
    starts = [i for i, row in enumerate(segment) if row.get("event") == "turn_start"]
    # zeta refuses send once a wake is published, so the terminal's own wake
    # cannot start before the input, even across a crash.
    if any(i < opened and _start_id(segment[i]) == turn_id for i in starts):
        raise ThreadInvariant("ambiguous turn ownership")
    after = [i for i in starts if i > opened]
    later = min([*after, *_inputs(segment, steered, opened + 1)], default=None)
    # The runner sends only after the active delivery is settled.
    if (
        later is not None
        and later not in after
        and segment[opened]["delivery_id"] == active
    ):
        raise ThreadInvariant("ambiguous turn ownership")
    return later


def _delivery_owner(rows, opened, interrupted):
    _transcript(rows[:opened])  # validate rows ahead of the input
    replies, steps = _transcript(rows[opened:])
    return Owner(
        "interrupted" if interrupted else "delivery",
        rows[opened]["delivery_id"],
        cards=_cards(rows),
        replies=replies,
        steps=steps,
    )


def _wake_owner(segment, turn_id):
    starts = [
        (i, row) for i, row in enumerate(segment) if row.get("event") == "turn_start"
    ]
    if turn_id is None:
        wake = starts[-1][1] if starts else None
        turn_id = _start_id(wake) if wake else None
    own = [i for i, row in starts if _start_id(row) == turn_id]
    if any(own and i > own[0] for i, row in starts if i not in own):
        raise ThreadInvariant("history wake/terminal mismatch")
    if turn_id is None and not any(row.get("role") == "assistant" for row in segment):
        _transcript(segment)  # validate, even when nothing is projected
        return Owner("empty", cards=_cards(segment))
    opened = own[0] if own else (starts[-1][0] if starts else 0)
    _transcript(segment[:opened])
    replies, steps = _transcript(segment[opened:])
    return Owner(
        "wake",
        turn_id=turn_id,
        starts=tuple(segment[i] for i in own),
        cards=_cards(segment),
        replies=replies,
        steps=steps,
    )


def _cards(rows):
    return tuple(row for row in rows if "notification" in row)


def _start_id(row):
    data = row.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("turn_id"), str):
        raise ThreadInvariant("invalid durable wake identity")
    return data["turn_id"]


def _bounded(value, limit):
    return (
        isinstance(value, str)
        and 1 <= len(value.encode()) <= limit
        and value.isprintable()
    )


def tool_identity(part):
    """(call id, name) of a block or frame holding `tool_call`; strict."""
    call = part.get("tool_call")
    if (
        not isinstance(call, dict)
        or not _bounded(call.get("id"), 256)
        or not _bounded(call.get("name"), 128)
        or not isinstance(call.get("arguments", {}), dict)
        or type(call.get("arguments_truncated", False)) is not bool
    ):
        raise ThreadInvariant("invalid history tool call")
    return call["id"], call["name"]


def tool_status(result):
    """A tool result's terminal status; image blocks must be metadata stubs."""
    blocks = result.get("content_blocks") or []
    if (
        not isinstance(result.get("content", ""), str)
        or type(result.get("is_error")) is not bool
        or type(result.get("is_canceled", False)) is not bool
        or result.get("structured_content_truncated") not in (None, True, False)
        or not isinstance(blocks, list)
        or any(
            not isinstance(block, dict)
            or block.get("type") != "image"
            or block.get("data_omitted") is not True
            or "data" in block
            for block in blocks
        )
    ):
        raise ThreadInvariant("invalid history tool result")
    if result.get("is_canceled"):
        return "canceled"
    return "error" if result["is_error"] else "done"


def _truncated(row):
    """Whether zeta replaced a history group with this marker row.

    At zeta 6074db7 (`history_projection.py:280-298`) a group that does not
    fit one frame becomes this one system row: an assistant group's
    tool_use parts are gone, while its later tool-result rows can remain.
    """
    return (
        row.get("role") == "system"
        and row.get("tool_result", False) is None
        and row.get("content") == [{"type": "text", "text": HISTORY_GROUP_TRUNCATED}]
    )


def _reply_text(row):
    return "\n".join(part["text"] for part in row["content"] if part["type"] == "text")


def _transcript(rows):
    """Replies and bounded tool steps of one part, in history order (D6)."""
    replies = tuple(
        (row["id"], text)
        for row in rows
        if row.get("role") == "assistant" and (text := _reply_text(row))
    )
    return replies, _steps(rows)


def _approval_carrier(row, carriers, seen):
    """Whether `row` is zeta's re-carry of calls that await approval.

    zeta persists each approval request as a synthetic assistant message
    that repeats the pending tool_use (zeta e30673e08
    `core/approval/__init__.py:1405-1414`); history projects it with the
    approval_request row's id. Only that exact shape is the same call: every
    part a tool_use repeating an earlier call of this part unchanged.
    """
    content = row.get("content")
    return (
        row.get("role") == "assistant"
        and row.get("id") in carriers
        and isinstance(content, list)
        and bool(content)
        and all(
            isinstance(part, dict)
            and part.get("type") == "tool_use"
            and isinstance(part.get("tool_call"), dict)
            and seen.get(part["tool_call"].get("id")) == part["tool_call"]
            for part in content
        )
    )


def _steps(rows):
    """The part's steps in history order, at most MAX_STEP_ROWS: one Call per
    top-level tool call and one Reasoning per nonblank thinking part.

    A call without a result in its part ended with the turn: it failed. A
    well-formed result whose call is unknown, after a truncation marker
    earlier in the same part, lost its call to the marker: it is skipped,
    not a card. Without such a marker it is invalid. A thinking part gives
    only its text: an empty one (encrypted-only, or redacted by the provider)
    is no step.
    """
    order, calls, ended, before, truncated, thoughts = [], {}, {}, 0, False, 0
    seen = {}
    carriers = {row["id"] for row in rows if row.get("event") == "approval_request"}
    for row in rows:
        truncated = truncated or _truncated(row)
        if _approval_carrier(row, carriers, seen):
            continue
        if row.get("role") == "assistant":
            # Thinking comes before the reply text it led to; a call after it.
            replied = before
            before += bool(_reply_text(row))
            for part in row["content"]:
                if part["type"] == "text" and part["text"]:
                    replied = before
                elif part["type"] == "thinking" and (text := thinking_text(part)):
                    order.append(Reasoning(replied, thoughts, text))
                    thoughts += 1
                elif part["type"] == "tool_use":
                    call_id, name = tool_identity(part)
                    if call_id in calls:
                        raise ThreadInvariant("duplicate history tool call")
                    calls[call_id] = (before, name, part["tool_call"])
                    order.append(call_id)
                    seen[call_id] = part["tool_call"]
        if (result := row.get("tool_result")) is None:
            continue
        call_id = result.get("tool_call_id") if isinstance(result, dict) else None
        if (
            not isinstance(call_id, str)
            or call_id in ended
            or (call_id not in calls and not truncated)
        ):
            raise ThreadInvariant("unmatched history tool result")
        status = tool_status(result)  # a skipped result is still validated
        if call_id in calls:
            ended[call_id] = (status, result)

    def step(item):
        if isinstance(item, Reasoning):
            return item
        before, name, call = calls[item]
        return Call(
            before,
            item,
            name,
            call.get("arguments", {}),
            call.get("arguments_truncated", False),
            *ended.get(item, ("error", None)),
        )

    return tuple(map(step, order[:MAX_STEP_ROWS]))


def _segments(rows, active, idle):
    """Split history at served_turn_end and classify each segment once.

    Yields (part, owner, end) in history order: `end` is the served_turn_end
    row a part owns, or None for an interrupted part and the open tail.
    """
    segment = []
    for row in rows:
        if row.get("event") != "served_turn_end":
            segment.append(row)
            continue
        end = row["data"]
        if end["reason"] not in ("completed", "error", "user_stop", "disconnect"):
            raise ThreadInvariant("invalid durable terminal")
        if not isinstance(end["turn_id"], str) or not end["turn_id"]:
            raise ThreadInvariant("invalid durable turn identity")
        for part, owner in classify_segment(segment, end["turn_id"], active, False):
            yield part, owner, None if owner.kind == "interrupted" else row
        segment = []
    for part, owner in classify_segment(segment, None, active, idle):
        yield part, owner, None


def _turn_associations(session, owner, proofs, ambiguous):
    # The active history's public notification rows link sources to this turn.
    # Optional turn_start evidence must agree, but cannot substitute for a source row.
    sources = {}
    for row in owner.cards:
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
    if owner.starts:
        try:
            (start,) = owner.starts
            cause = start["data"]["cause"]
            if not isinstance(cause, list):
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


def completed_turns(session, rows, cursor, live, active, idle):
    """Resolve association ownership branch-globally before projecting terminals.

    Returns the turns to project, the new cursor, the running turn, and the
    open tail's owner. An open-tail wake is not proof of a running turn: zeta
    can commit a wake's turn_start and then abandon it. The running turn
    (terminal "running") is the open tail of a busy session, a delivery or a
    wake, or None: only its decided interim replies are texted while it runs.
    `active` and `idle` are as for classify_segment.
    """
    proofs = _branch_associations(session, rows, live)
    *ended, last = _segments(rows, active, idle)
    seen, ambiguous = set(), set()
    for _, owner, _ in (*ended, last):
        for row in owner.cards:
            if row["id"] in seen:
                ambiguous.add(row["id"])
            seen.add(row["id"])
    _, tail_owner, _ = last
    if tail_owner.kind == "interrupted":
        ended.append(last)
    # Only new foreground terminals need delivery/approval effects. Historical
    # wakes are reconsidered because a late owner can be appended after their
    # cursor. The cursor is the last row of the last ended part.
    past_cursor = not any(row["id"] == cursor for row in rows)
    turns, cursor_after = [], None
    for part, owner, end in ended:
        if end is None:
            turn = ReplayTurn(
                owner.delivery_id,
                "interrupted",
                owner.delivery_id,
                owner.replies,
                steps=owner.steps,
            )
            cursor_after = part[-1]["id"]
        else:
            wake = owner.delivery_id is None
            turn = ReplayTurn(
                end["data"]["turn_id"],
                end["data"]["reason"],
                owner.delivery_id,
                owner.replies,
                _turn_associations(session, owner, proofs, ambiguous) if wake else (),
                owner.steps,
            )
            cursor_after = end["id"]
        if past_cursor or turn.associations:
            turns.append((turn, part))
        past_cursor |= any(row["id"] == cursor for row in part) or (
            cursor_after == cursor
        )
    running = None
    if not idle and tail_owner.kind == "delivery":
        running = ReplayTurn(
            None,
            "running",
            tail_owner.delivery_id,
            tail_owner.replies,
            steps=tail_owner.steps,
        )
    elif not idle and tail_owner.kind == "wake" and tail_owner.turn_id:
        running = ReplayTurn(
            tail_owner.turn_id,
            "running",
            None,
            tail_owner.replies,
            _turn_associations(session, tail_owner, proofs, ambiguous),
            tail_owner.steps,
        )
    return turns, cursor_after, running, tail_owner
