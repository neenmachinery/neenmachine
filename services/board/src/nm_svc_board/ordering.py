"""Plan ordered splices over canonical rows, keeping tombstones in the sequence."""

from .model import BoardError


def _facts(order, live, targets):
    ids = [i for i in order if i in live]
    return [
        {"id": identifier, "after": after, "before": before}
        for after, identifier, before in zip([None, *ids], ids, [*ids[1:], None])
        if identifier in targets
    ]


def _insert(order, ids, after, before):
    if before is not None:
        slot = order.index(before)
    elif after is not None:
        slot = order.index(after) + 1
    else:
        slot = len(order)
    order[slot:slot] = ids


def replay(order, moves):
    targets = {move["id"] for move in moves}
    result = [i for i in order if i not in targets]
    run = []
    for move in moves:
        if not run:
            after = move["after"]
        run.append(move["id"])
        if move["before"] not in targets:
            _insert(result, run, after, move["before"])
            run = []
    return result


def plan(order, before, after, moves, *, undoing):
    targets = {move["id"] for move in moves}
    inverse = _facts(order, before, targets)
    if undoing:
        desired = replay(order, moves)
    else:
        initial = {identifier: slot for slot, identifier in enumerate(order)}
        desired = list(order)
        for move in moves:
            identifier, left, right = (move[key] for key in ("id", "after", "before"))
            if (
                left is not None
                and right is not None
                and (
                    initial[left] >= initial[right]
                    or desired.index(left) >= desired.index(right)
                )
            ):
                raise BoardError(
                    422, "invalid_operation", "move anchors are not in order"
                )
            desired.remove(identifier)
            _insert(desired, [identifier], left, right)
    forward = _facts(desired, after, targets)
    return replay(order, forward), forward, inverse
