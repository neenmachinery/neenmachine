"""Private replay decoder for the main-thread runner."""

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace

from .main_thread import ReplayTurn, Steer, ThreadInvariant
from .steps import MAX_STEP_ROWS, Call, Reasoning, thinking_text

# zeta 6074db7 HISTORY_GROUP_TRUNCATED (server/handlers/history_projection.py:70)
HISTORY_GROUP_TRUNCATED = "[history group too large; truncated]"


@dataclass(frozen=True, slots=True)
class Owner:
    """Who owns one part of a history segment, and the rows it owns."""

    kind: str  # "delivery", "interrupted", "wake", or "empty"
    delivery_id: str | None = None
    turn_id: str | None = None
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
    evidence of a turn. A hard crash writes no terminal for a delivery either, and after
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
        return Owner("empty")
    opened = own[0] if own else (starts[-1][0] if starts else 0)
    _transcript(segment[:opened])
    replies, steps = _transcript(segment[opened:])
    return Owner(
        "wake",
        turn_id=turn_id,
        replies=replies,
        steps=steps,
    )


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


def completed_turns(rows, cursor, active, idle):
    """The ended turns after `cursor` to project, and the new cursor.

    Returns the turns, the new cursor (the last row of the last ended part),
    and the open tail's owner. `active` and `idle` are as for
    classify_segment.
    """
    *ended, last = _segments(rows, active, idle)
    _, tail_owner, _ = last
    if tail_owner.kind == "interrupted":
        ended.append(last)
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
            turn = ReplayTurn(
                end["data"]["turn_id"],
                end["data"]["reason"],
                owner.delivery_id,
                owner.replies,
                owner.steps,
            )
            cursor_after = end["id"]
        if past_cursor:
            turns.append((turn, part))
        past_cursor |= any(row["id"] == cursor for row in part) or (
            cursor_after == cursor
        )
    return turns, cursor_after, tail_owner


# Dormant NM-283 S3 composite replay and stop-planning helpers: directly
# unit-tested here and unreachable from production control flow until Slice 4.


@dataclass(frozen=True, slots=True)
class CompositeOwner:
    """Owner of one segment or coalesced steer chain in composite replay."""

    kind: str  # "delivery", "interrupted", "wake", or "empty"
    delivery_id: str | None = None
    turn_id: str | None = None
    replies: tuple[tuple[str, str], ...] = ()
    steps: tuple[Call | Reasoning, ...] = ()
    # Delivery IDs that started the provider turn: `(head_delivery_id,)` for the
    # predecessor, or the opening mapped steer IDs for a steer continuation.
    owner_delivery_ids: tuple[str, ...] = ()
    # Mapped steer delivery IDs proven delivered in this part/chain, in order.
    delivered_steers: tuple[str, ...] = ()
    # Mapped steer delivery IDs proven dropped in history, in order.
    dropped_steers: tuple[str, ...] = ()
    # True when this part is a steer-started successor continuation.
    continuation: bool = False


@dataclass(frozen=True, slots=True)
class CompositeTurn:
    """One completed turn: plain delivery/wake or coalesced steer chain."""

    turn: ReplayTurn
    rows: tuple[dict, ...]
    delivered_steers: tuple[str, ...] = ()
    dropped_steers: tuple[str, ...] = ()
    successor_turn_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CompositeReplay:
    """Pure result of composite replay over durable history and steer mappings."""

    turns: tuple[CompositeTurn, ...]
    next_cursor: str | None
    tail_owner: CompositeOwner
    predecessor_ended: bool
    chain_open: bool
    delivered_steers: tuple[str, ...]
    dropped_steers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StopDecision:
    """Pure stop reconciliation plan for a logical head and its mapped steers."""

    running_owner: str  # "predecessor" | "continuation" | "uncertain" | "none"
    owner_delivery_ids: tuple[str, ...]
    need_clear_steering: bool
    abort_delivery_id: str | None
    status_check_delivery_ids: tuple[str, ...]
    cancel_awaiting_fallback_ids: tuple[str, ...]
    settle_delivered_ids: tuple[str, ...]
    ready_to_finalize: bool


def _unique_order(items: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def _steered_composite(rows: Sequence[dict]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Validate steer delivery_status rows and return (delivered, dropped) in order."""
    delivered: list[str] = []
    dropped: list[str] = []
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
            delivered.append(identity)
        else:
            dropped.append(identity)
    return _unique_order(delivered), _unique_order(dropped)


def _opening_steers(
    rows: Sequence[dict], mapped_steers: AbstractSet[str]
) -> tuple[str, ...]:
    """Mapped steer delivery IDs delivered at the start of a continuation,
    before the continuation's first assistant output or tool result."""
    owners: list[str] = []
    for row in rows:
        if row.get("role") == "assistant" or row.get("tool_result") is not None:
            break
        if (
            row.get("event") == "delivery_status"
            and row.get("method") == "steer"
            and row.get("status") == "delivered"
            and row.get("delivery_id") in mapped_steers
        ):
            owners.append(row["delivery_id"])
    return _unique_order(owners)


def _merge_composite_steps(
    owners: Sequence[CompositeOwner],
) -> tuple[Call | Reasoning, ...]:
    """Merge predecessor and successor steps in history order with deterministic
    `replies_before` offsets and monotonic `Reasoning.ordinal` numbering."""
    reply_offset = 0
    reasoning_ordinal = 0
    seen_calls: set[str] = set()
    merged: list[Call | Reasoning] = []
    for owner in owners:
        for step in owner.steps:
            if isinstance(step, Reasoning):
                merged.append(
                    Reasoning(
                        step.replies_before + reply_offset,
                        reasoning_ordinal,
                        step.text,
                    )
                )
                reasoning_ordinal += 1
            else:
                if step.call_id in seen_calls:
                    raise ThreadInvariant("duplicate history tool call")
                seen_calls.add(step.call_id)
                merged.append(
                    replace(step, replies_before=step.replies_before + reply_offset)
                )
        reply_offset += len(owner.replies)
    return tuple(merged[:MAX_STEP_ROWS])


def _first_mapped_steer_index(
    segment: Sequence[dict], mapped_steers: AbstractSet[str]
) -> int | None:
    """First row index of a mapped delivered steer in `segment`."""
    for i, row in enumerate(segment):
        if (
            row.get("role") == "user"
            and row.get("delivery_id") in mapped_steers
            or (
                row.get("event") == "delivery_status"
                and row.get("method") == "steer"
                and row.get("status") == "delivered"
                and row.get("delivery_id") in mapped_steers
            )
        ):
            return i
    return None


def _successor_part(
    rows: Sequence[dict],
    turn_id: str | None,
    active: str,
    interrupted: bool,
    mapped_steers: AbstractSet[str],
    all_mapped_steers: AbstractSet[str],
) -> CompositeOwner:
    """Classify one steer-started successor part owned by `active`."""
    first_steer = _first_mapped_steer_index(rows, mapped_steers)
    assert first_steer is not None
    starts = [
        (i, row)
        for i, row in enumerate(rows)
        if row.get("event") == "turn_start" and i <= first_steer
    ]
    resolved_turn_id = turn_id
    if resolved_turn_id is None:
        wake = starts[-1][1] if starts else None
        resolved_turn_id = _start_id(wake) if wake else None
    own = [i for i, row in starts if _start_id(row) == resolved_turn_id]
    if any(own and i > own[0] for i, _ in starts if i not in own):
        raise ThreadInvariant("history wake/terminal mismatch")
    opened = own[0] if own else (starts[-1][0] if starts else 0)
    _transcript(rows[:opened])
    replies, steps = _transcript(rows[opened:])
    delivered, _ = _steered_composite(rows[opened:])
    all_dropped = _steered_composite(rows)[1]
    mapped_delivered = tuple(d for d in delivered if d in mapped_steers)
    mapped_dropped = tuple(d for d in all_dropped if d in all_mapped_steers)
    owners = _opening_steers(rows[opened:], mapped_steers)
    return CompositeOwner(
        kind="interrupted" if interrupted else "delivery",
        delivery_id=active,
        turn_id=None if interrupted else resolved_turn_id,
        replies=replies,
        steps=steps,
        owner_delivery_ids=owners,
        delivered_steers=mapped_delivered,
        dropped_steers=mapped_dropped,
        continuation=True,
    )


def _delivery_part_composite(
    rows: Sequence[dict],
    opened: int,
    interrupted: bool,
    active: str | None,
    turn_id: str | None,
    mapped_steers: AbstractSet[str],
    all_mapped_steers: AbstractSet[str],
) -> CompositeOwner:
    _transcript(rows[:opened])
    replies, steps = _transcript(rows[opened:])
    delivery_id = rows[opened]["delivery_id"]
    delivered_in_part, _ = _steered_composite(rows[opened:])
    _, dropped_in_rows = _steered_composite(rows)
    mapped_delivered = (
        tuple(d for d in delivered_in_part if d in mapped_steers)
        if delivery_id == active
        else ()
    )
    mapped_dropped = (
        tuple(d for d in dropped_in_rows if d in all_mapped_steers)
        if delivery_id == active
        else ()
    )
    return CompositeOwner(
        kind="interrupted" if interrupted else "delivery",
        delivery_id=delivery_id,
        turn_id=None if interrupted else turn_id,
        replies=replies,
        steps=steps,
        owner_delivery_ids=(delivery_id,),
        delivered_steers=mapped_delivered,
        dropped_steers=mapped_dropped,
        continuation=False,
    )


def _wake_part_composite(
    segment: Sequence[dict],
    turn_id: str | None,
    all_mapped_steers: AbstractSet[str],
) -> CompositeOwner:
    owner = _wake_owner(segment, turn_id)
    _, dropped = _steered_composite(segment)
    mapped_dropped = tuple(d for d in dropped if d in all_mapped_steers)
    return CompositeOwner(
        kind=owner.kind,
        delivery_id=owner.delivery_id,
        turn_id=owner.turn_id,
        replies=owner.replies,
        steps=owner.steps,
        owner_delivery_ids=(),
        delivered_steers=(),
        dropped_steers=mapped_dropped,
        continuation=False,
    )


def classify_segment_composite(
    segment: Sequence[dict],
    turn_id: str | None,
    active: str | None,
    idle: bool,
    steers: Sequence[Steer] = (),
) -> tuple[tuple[list[dict], CompositeOwner], ...]:
    """Classify one history segment with explicit durable steer mappings.

    When `steers` contains mapped steers for `active`:
    - A delivered steer inside `active`'s delivery segment stays input inside
      that predecessor part (`owner_delivery_ids == (active,)`).
    - A segment opened by one or more delivered mapped steers (with no plain
      `send` delivery before them) is classified as a steer-started successor
      continuation owned by `active`, with `continuation=True` and
      `owner_delivery_ids` naming the opening mapped steer delivery IDs.
    - Unmapped steers keep existing wake behavior unchanged.
    """
    all_mapped = frozenset(s.delivery_id for s in steers) if active else frozenset()
    mapped = (
        frozenset(
            s.delivery_id for s in steers if s.state not in ("dropped", "cancelled")
        )
        if active
        else frozenset()
    )
    delivered_all, _ = _steered_composite(segment)
    steered_set = set(delivered_all) | set(mapped)
    parts: list[tuple[list[dict], CompositeOwner]] = []
    remaining = list(segment)

    while True:
        opened_send = next(_inputs(remaining, steered_set), None)
        delivered_rem, _ = _steered_composite(remaining)
        has_mapped_delivered = bool(active and any(d in mapped for d in delivered_rem))
        first_steer = (
            _first_mapped_steer_index(remaining, mapped)
            if has_mapped_delivered
            else None
        )

        # If a mapped steer continuation begins before any plain send input,
        # classify the continuation part first (handling crash-then-later-opener).
        if first_steer is not None and (
            opened_send is None or first_steer < opened_send
        ):
            after_starts = [
                i
                for i, row in enumerate(remaining)
                if row.get("event") == "turn_start" and i > first_steer
            ]
            later_candidates = [*after_starts]
            if opened_send is not None:
                later_candidates.append(opened_send)
            later = min(later_candidates, default=None)
            if (
                later is not None
                and _is_input(remaining[later], steered_set)
                and later > 0
                and remaining[later - 1].get("event") == "delivery_tool_policy_changed"
            ):
                later -= 1
            rows_part = remaining[:later]
            interrupted = later is not None or (turn_id is None and idle)
            parts.append(
                (
                    rows_part,
                    _successor_part(
                        rows_part,
                        None if later is not None else turn_id,
                        active,
                        interrupted,
                        mapped,
                        all_mapped,
                    ),
                )
            )
            if later is None:
                return tuple(parts)
            remaining = remaining[later:]
            continue

        if opened_send is None:
            parts.append(
                (remaining, _wake_part_composite(remaining, turn_id, all_mapped))
            )
            return tuple(parts)

        later = _next_opener(remaining, opened_send, turn_id, active, steered_set)
        if (
            later is not None
            and _is_input(remaining[later], steered_set)
            and remaining[later - 1].get("event") == "delivery_tool_policy_changed"
        ):
            later -= 1
        rows_part = remaining[:later]
        interrupted = later is not None or (
            turn_id is None
            and (idle or rows_part[opened_send]["delivery_id"] != active)
        )
        parts.append(
            (
                rows_part,
                _delivery_part_composite(
                    rows_part,
                    opened_send,
                    interrupted,
                    active,
                    None if later is not None else turn_id,
                    mapped,
                    all_mapped,
                ),
            )
        )
        if later is None:
            return tuple(parts)
        remaining = remaining[later:]


def _segments_composite(
    rows: Sequence[dict],
    active: str | None,
    idle: bool,
    steers: Sequence[Steer],
):
    segment: list[dict] = []
    for row in rows:
        if row.get("event") != "served_turn_end":
            segment.append(row)
            continue
        end = row["data"]
        if end["reason"] not in ("completed", "error", "user_stop", "disconnect"):
            raise ThreadInvariant("invalid durable terminal")
        if not isinstance(end["turn_id"], str) or not end["turn_id"]:
            raise ThreadInvariant("invalid durable turn identity")
        for part, owner in classify_segment_composite(
            segment, end["turn_id"], active, False, steers
        ):
            yield part, owner, None if owner.kind == "interrupted" else row
        segment = []
    for part, owner in classify_segment_composite(segment, None, active, idle, steers):
        yield part, owner, None


def _has_unresolved_steer(
    steers: Sequence[Steer],
    delivered_in_chain: AbstractSet[str],
    dropped_in_chain: AbstractSet[str],
) -> bool:
    for steer in steers:
        if steer.state in ("reserved", "queued"):
            if (
                steer.delivery_id not in delivered_in_chain
                and steer.delivery_id not in dropped_in_chain
            ):
                return True
        elif steer.state == "delivered" and steer.delivery_id not in delivered_in_chain:
            return True
    return False


def _build_single_turn(
    part: Sequence[dict], owner: CompositeOwner, end: dict | None
) -> tuple[CompositeTurn, str]:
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
        turn = ReplayTurn(
            end["data"]["turn_id"],
            end["data"]["reason"],
            owner.delivery_id,
            owner.replies,
            owner.steps,
        )
        cursor_after = end["id"]
    return (
        CompositeTurn(
            turn=turn,
            rows=tuple(part),
            delivered_steers=owner.delivered_steers,
            dropped_steers=owner.dropped_steers,
        ),
        cursor_after,
    )


def _coalesce_chain(
    chain: Sequence[tuple[list[dict], CompositeOwner, dict | None]],
) -> tuple[CompositeTurn, str]:
    _, pred_owner, pred_end = chain[0]
    last_part, _, last_end = chain[-1]
    owners = [owner for _, owner, _ in chain]
    replies = tuple(reply for owner in owners for reply in owner.replies)
    steps = _merge_composite_steps(owners)
    delivered = _unique_order(
        [sid for owner in owners for sid in owner.delivered_steers]
    )
    dropped = _unique_order([sid for owner in owners for sid in owner.dropped_steers])
    turn_id = (
        pred_end["data"]["turn_id"] if pred_end is not None else pred_owner.delivery_id
    )
    terminal = "interrupted" if last_end is None else last_end["data"]["reason"]
    cursor_after = last_part[-1]["id"] if last_end is None else last_end["id"]
    combined_rows: list[dict] = []
    successor_ids: list[str] = []
    for index, (part, _, end) in enumerate(chain):
        combined_rows.extend(part)
        if end is not None:
            combined_rows.append(end)
            if index > 0:
                successor_ids.append(end["data"]["turn_id"])
    return (
        CompositeTurn(
            turn=ReplayTurn(
                turn_id,
                terminal,
                pred_owner.delivery_id,
                replies,
                steps=steps,
            ),
            rows=tuple(combined_rows),
            delivered_steers=delivered,
            dropped_steers=dropped,
            successor_turn_ids=tuple(successor_ids),
        ),
        cursor_after,
    )


def completed_turns_composite(
    rows: Sequence[dict],
    cursor: str | None,
    active: str | None,
    idle: bool,
    steers: Sequence[Steer] = (),
) -> CompositeReplay:
    """Coalesce an active head's predecessor with its adjacent steer-started
    successor chain into one deterministic CompositeTurn, holding the chain open
    while any mapped steer is still queued/unresolved or a successor is running."""
    *ended, last = _segments_composite(rows, active, idle, steers)
    _, tail_owner, _ = last
    if tail_owner.kind == "interrupted":
        ended.append(last)
        tail_owner = CompositeOwner("empty")

    predecessor_ended = False
    chain_open = False
    active_delivered: list[str] = []
    active_dropped: list[str] = []

    grouped: list[tuple[CompositeTurn, str]] = []
    index = 0
    while index < len(ended):
        part, owner, end = ended[index]
        if active and owner.delivery_id == active and not owner.continuation:
            chain = [(part, owner, end)]
            index += 1
            while (
                index < len(ended)
                and ended[index][1].continuation
                and ended[index][1].delivery_id == active
            ):
                chain.append(ended[index])
                index += 1
            pred_end = chain[0][2]
            predecessor_ended = pred_end is not None
            chain_delivered = _unique_order(
                [sid for _, o, _ in chain for sid in o.delivered_steers]
            )
            chain_dropped = _unique_order(
                [sid for _, o, _ in chain for sid in o.dropped_steers]
            )
            active_delivered.extend(chain_delivered)
            active_dropped.extend(chain_dropped)

            at_tail = index == len(ended)
            tail_is_continuation = (
                at_tail and tail_owner.continuation and tail_owner.delivery_id == active
            )
            if tail_is_continuation:
                active_delivered.extend(tail_owner.delivered_steers)
                active_dropped.extend(tail_owner.dropped_steers)
                chain_open = True
                all_owners = [*(o for _, o, _ in chain), tail_owner]
                tail_owner = CompositeOwner(
                    kind=tail_owner.kind,
                    delivery_id=active,
                    turn_id=pred_end["data"]["turn_id"]
                    if pred_end
                    else tail_owner.turn_id,
                    replies=tuple(r for o in all_owners for r in o.replies),
                    steps=_merge_composite_steps(all_owners),
                    owner_delivery_ids=tail_owner.owner_delivery_ids,
                    delivered_steers=_unique_order(active_delivered),
                    dropped_steers=_unique_order(active_dropped),
                    continuation=True,
                )
                break

            if (
                at_tail
                and pred_end is not None
                and chain[-1][2] is not None
                and _has_unresolved_steer(
                    steers, set(chain_delivered), set(chain_dropped)
                )
            ):
                chain_open = True
                break

            grouped.append(_coalesce_chain(chain))
        else:
            grouped.append(_build_single_turn(part, owner, end))
            index += 1

    if active and not chain_open and tail_owner.delivery_id == active:
        chain_open = True
        active_delivered.extend(tail_owner.delivered_steers)
        active_dropped.extend(tail_owner.dropped_steers)
    elif active and tail_owner.dropped_steers:
        active_dropped.extend(tail_owner.dropped_steers)

    past_cursor = not any(row["id"] == cursor for row in rows)
    turns: list[CompositeTurn] = []
    cursor_after = cursor if not past_cursor else None
    for item, item_cursor in grouped:
        if past_cursor:
            turns.append(item)
        if (
            past_cursor
            or cursor_after is None
            or item_cursor == cursor
            or any(row["id"] == cursor for row in item.rows)
        ):
            cursor_after = item_cursor
        past_cursor |= (
            any(row["id"] == cursor for row in item.rows) or item_cursor == cursor
        )
    if not turns and not past_cursor and cursor is not None:
        cursor_after = cursor
    return CompositeReplay(
        turns=tuple(turns),
        next_cursor=cursor_after,
        tail_owner=tail_owner,
        predecessor_ended=predecessor_ended,
        chain_open=chain_open,
        delivered_steers=_unique_order(active_delivered),
        dropped_steers=_unique_order(active_dropped),
    )


def plan_stop(
    *,
    head_delivery_id: str,
    steers: Sequence[Steer],
    replay: CompositeReplay,
    idle: bool,
    awaiting_fallback_ids: AbstractSet[str] = frozenset(),
    aborts_sent: AbstractSet[str] = frozenset(),
) -> StopDecision:
    """Pure stop reconciliation plan for a logical head and all mapped steers.

    Distinguishes predecessor ownership (`expected_delivery_id=head_delivery_id`)
    from mapped-steer continuation ownership (`expected_delivery_id=steer.delivery_id`)
    and fails closed (`running_owner="uncertain"`, `abort_delivery_id=None`,
    `ready_to_finalize=False`) when a non-idle provider turn has unproven ownership.
    """
    delivered_in_history = set(replay.delivered_steers)
    dropped_in_history = set(replay.dropped_steers)
    tail = replay.tail_owner

    # 1. Identify steers already proven delivered in history that still need
    # local settlement into `joined`.
    settle_delivered = tuple(
        s.event_id
        for s in steers
        if s.state in ("reserved", "queued") and s.delivery_id in delivered_in_history
    )

    # 2. Identify already protocol-dropped steers awaiting fallback that must
    # be cancelled directly under the stopped head without RPC.
    cancel_fallback = tuple(
        s.event_id
        for s in steers
        if (s.state == "dropped" and s.event_id in awaiting_fallback_ids)
        or (s.state in ("reserved", "queued") and s.delivery_id in dropped_in_history)
    )

    # 3. Remaining nonterminal steers need delivery_status reconciliation; any
    # `queued` steer requires `clear_steering` BEFORE foreground abort.
    remaining_nonterminal = tuple(
        s
        for s in steers
        if s.state in ("reserved", "queued")
        and s.delivery_id not in delivered_in_history
        and s.delivery_id not in dropped_in_history
    )
    need_clear = any(s.state == "queued" for s in remaining_nonterminal)
    status_checks = tuple(s.delivery_id for s in remaining_nonterminal)

    # 4. Classify running foreground turn ownership strictly from replay proof.
    if idle:
        running_owner = "none"
        owner_ids: tuple[str, ...] = ()
    elif (
        tail.kind == "delivery"
        and not tail.continuation
        and tail.delivery_id == head_delivery_id
        and head_delivery_id in tail.owner_delivery_ids
    ):
        running_owner = "predecessor"
        owner_ids = (head_delivery_id,)
    elif (
        tail.kind == "delivery"
        and tail.continuation
        and tail.delivery_id == head_delivery_id
        and tail.owner_delivery_ids
    ):
        running_owner = "continuation"
        owner_ids = tail.owner_delivery_ids
    else:
        running_owner = "uncertain"
        owner_ids = ()

    # 5. Select conditional foreground abort target only when ownership is proven
    # and no member of that provider turn's owner set has been aborted yet.
    abort_target: str | None = None
    if running_owner in ("predecessor", "continuation") and not any(
        oid in aborts_sent for oid in owner_ids
    ):
        abort_target = owner_ids[0]

    # 6. Ready to finalize only when idle, ownership is settled ("none"), and
    # zero nonterminal or awaiting-fallback steers remain.
    ready = (
        idle
        and running_owner == "none"
        and not remaining_nonterminal
        and not cancel_fallback
        and not settle_delivered
    )

    return StopDecision(
        running_owner=running_owner,
        owner_delivery_ids=owner_ids,
        need_clear_steering=need_clear,
        abort_delivery_id=abort_target,
        status_check_delivery_ids=status_checks,
        cancel_awaiting_fallback_ids=cancel_fallback,
        settle_delivered_ids=settle_delivered,
        ready_to_finalize=ready,
    )
