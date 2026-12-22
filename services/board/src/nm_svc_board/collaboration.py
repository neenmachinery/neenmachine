"""Targeted apply and selective undo over the canonical board."""

import json
import re
from dataclasses import dataclass, field
from itertools import chain
from uuid import uuid4

from . import ordering, storage
from .layout import canonical_ids, compose_cluster, compose_context
from .model import Author, BoardError
from .render import image_warnings, render_png
from .scene import (
    MAX_EXTENT,
    Bounds,
    canonical_scene,
    closure,
    element_bounds,
    relations,
    scene_bounds,
    unlink_deleted,
)


@dataclass
class Snapshot:
    board: dict
    elements: dict[str, dict]
    revisions: dict[str, int]
    cursor: int
    actors: dict[str, dict]
    tombstones: list
    clusters: dict[str, str]


def _cursor(db, board_id):
    return db.execute(
        "SELECT coalesce(max(cursor),0) FROM board_operations WHERE board_id=?",
        (board_id,),
    ).fetchone()[0]


def watch_cursor(board_id: str, after: int) -> tuple[int, str]:
    with storage._transaction() as db:
        title = storage._board(db, board_id)["title"]
        current = _cursor(db, board_id)
        fields = {"current_cursor": current, "retryable": False}
        if after > current:
            raise BoardError(
                409,
                "cursor_ahead",
                "watch cursor is ahead of this board.",
                fields=fields,
            )
        if (
            after
            and db.execute(
                "SELECT 1 FROM board_operations WHERE board_id=? AND cursor=?",
                (board_id, after),
            ).fetchone()
            is None
        ):
            raise BoardError(
                409,
                "cursor_pruned",
                "watch cursor is no longer available; read the board again.",
                fields=fields,
            )
        return current, title


def presence_context(board_id: str, focus: list[str], target: dict | None) -> int:
    with storage._transaction() as db:
        storage._board(db, board_id)
        rows = storage.element_rows(db, board_id) if focus else {}
        if len(set(focus)) != len(focus) or any(
            i not in rows or rows[i]["element_json"] is None for i in focus
        ):
            raise BoardError(
                422, "invalid_request", "focus must contain unique live element IDs."
            )
        if target is not None and any(
            not -MAX_EXTENT <= coordinate <= MAX_EXTENT
            for coordinate in target.values()
        ):
            raise BoardError(
                422,
                "invalid_request",
                "target coordinates must be inside the board extent.",
            )
        return _cursor(db, board_id)


def _snapshot(db, board_id: str) -> Snapshot:
    board = dict(storage._board(db, board_id))
    rows = storage.element_rows(db, board_id)
    clusters = {}
    for identifier, row in rows.items():
        if row["cluster_id"] is not None:
            clusters.setdefault(row["cluster_id"], identifier)
    return Snapshot(
        board,
        {
            i: json.loads(row["element_json"])
            for i, row in rows.items()
            if row["element_json"] is not None
        },
        {i: row["revision"] for i, row in rows.items()},
        _cursor(db, board_id),
        {i: _actor(row) for i, row in rows.items()},
        [
            json.loads(row["tombstone_json"])
            for row in rows.values()
            if row["tombstone_json"] is not None
        ],
        clusters,
    )


def _load(board_id):
    with storage._transaction() as db:
        return _snapshot(db, board_id)


def create(title: str, actor: Author) -> dict:
    identifier, now = uuid4().hex, storage._now()
    storage._prepare_activity_event(
        kind="board_created",
        object_id=identifier,
        occurred_at=now,
        author=actor,
        object_title=title,
        revision=0,
    )
    with storage._transaction(write=True) as db:
        storage._insert(
            db,
            "boards",
            {
                "id": identifier,
                "title": title,
                "revision": 0,
                "created_at": now,
                "updated_at": now,
                "created_by": actor.name,
                "created_login": actor.login,
                "updated_by": actor.name,
                "updated_login": actor.login,
            },
        )
        storage.append_activity_event(
            db,
            kind="board_created",
            object_id=identifier,
            occurred_at=now,
            author=actor,
            object_title=title,
            revision=0,
        )
    return read(identifier)


def rename(board_id: str, title: str, actor: Author) -> dict:
    storage.validate_activity_author(actor, required=True)
    with storage._transaction(write=True) as db:
        board = storage._board(db, board_id)
        now = storage._now(board["updated_at"])
        storage._prepare_activity_event(
            kind="board_renamed",
            object_id=board["id"],
            occurred_at=now,
            author=actor,
            object_title=title,
            revision=board["revision"],
        )
        db.execute(
            "UPDATE boards SET title=?, updated_at=?, updated_by=?, updated_login=? WHERE id=?",
            (
                title,
                now,
                actor.name,
                actor.login,
                board_id,
            ),
        )
        board = storage._board(db, board_id)
        storage.append_activity_event(
            db,
            kind="board_renamed",
            object_id=board["id"],
            occurred_at=board["updated_at"],
            author=actor,
            object_title=board["title"],
            revision=board["revision"],
        )
    return {key: board[key] for key in ("id", "title", "revision", "updated_at")}


def list_boards(limit: int, offset: int) -> dict:
    with storage._transaction() as db:
        total = db.execute(
            "SELECT count(*) FROM boards WHERE deleted_at IS NULL"
        ).fetchone()[0]
        rows = db.execute(
            "SELECT id,title,revision,updated_at FROM boards WHERE deleted_at IS NULL "
            "ORDER BY updated_at DESC,id LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _actor(row):
    return {key: row[f"actor_{key}"] for key in ("kind", "name", "login")}


def scene(board_id: str, presence=()) -> dict:
    snap = _load(board_id)
    scene = list(snap.elements.values())
    regions = {}
    manifest = []
    for i, element in snap.elements.items():
        group = element.get("customData", {}).get("board", {}).get("layoutGroupId")
        if group:
            regions.setdefault(group, []).append(element)
        if element["type"] == "frame" and element.get("name"):
            regions.setdefault(element["name"], []).append(element)
        manifest.append(
            {
                "element": element,
                "bounds": _rect(element_bounds(element)),
                "revision": snap.revisions[i],
                "relations": sorted(relations(element)),
                "last_actor": snap.actors[i],
            }
        )
    return {
        **snap.board,
        "cursor": snap.cursor,
        "bounds": _rect(scene_bounds(scene)),
        "regions": [
            {"name": name, "bounds": _rect(scene_bounds(elements))}
            for name, elements in regions.items()
        ],
        "elements": manifest,
        "tombstones": [
            {"id": i, "revision": revision, "position": position}
            for position, (i, revision) in enumerate(snap.revisions.items())
            if i not in snap.elements
        ],
        "presence": list(presence),
        "warnings": image_warnings(scene),
        "render_url": f"/board/api/boards/{board_id}/render.png?revision={snap.board['revision']}",
    }


def compact(snapshot: dict) -> dict:
    return {
        **{k: v for k, v in snapshot.items() if k != "tombstones"},
        "elements": [
            {
                **item,
                "element": {
                    k: v
                    for k, v in item["element"].items()
                    if k not in {"points", "pressures"}
                },
            }
            if item["element"]["type"] == "freedraw"
            else item
            for item in snapshot["elements"]
        ],
    }


def read(board_id: str, presence=()) -> dict:
    return compact(scene(board_id, presence))


def render_source(board_id: str, revision: int) -> list[dict]:
    snap = _load(board_id)
    current = snap.board["revision"]
    if current != revision:
        raise BoardError(
            409,
            "stale_revision",
            f"board changed since revision {revision}; read revision {current} before retrying.",
            {"id": board_id, "revision": current},
        )
    return list(snap.elements.values())


def _fact(row):
    fact = dict(row)
    for key in ("forward", "inverse", "revisions", "closure"):
        value = fact.pop(f"{key}_json")
        fact[key] = json.loads(value) if value is not None else None
    for key in ("forward", "inverse"):
        value = fact[key]
        if value is not None and not isinstance(value.get("moves"), list):
            fact[key] = storage.operation_fact(value, [])
    return fact


def operations_after(board_id: str, after: int, limit: int) -> list[dict]:
    with storage._transaction() as db:
        storage._board(db, board_id)
        return [
            _fact(row) for row in storage.operation_rows(db, board_id, after, limit)
        ]


def delta(fact):
    return {
        "operation_id": fact["id"],
        "board_revision": fact["board_revision"],
        "actor": _actor(fact),
        "summary": fact["summary"],
        "elements": fact["forward"]["elements"],
        "moves": fact["forward"]["moves"],
        "element_revisions": fact["revisions"],
        "occurred_at": fact["occurred_at"],
    }


def _undo_changes(snap, fact):
    inverse = fact["inverse"]["elements"]
    actual = {
        i: snap.revisions.get(i)
        for i in closure(set(inverse), snap.elements, _merge(snap.elements, inverse))
        | _anchors(fact["inverse"]["moves"])
    }
    return _diff(fact["closure"], actual)


def history(board_id: str, limit: int, before: int | None) -> dict:
    with storage._transaction() as db:
        snap = _snapshot(db, board_id)
        rows = db.execute(
            "SELECT * FROM board_operations WHERE board_id=? AND (? IS NULL OR cursor<?) "
            "ORDER BY cursor DESC LIMIT ?",
            (board_id, before, before, limit + 1),
        ).fetchall()
    items = []
    for row in rows[:limit]:
        fact = _fact(row)
        item = delta(fact)
        del item["moves"]
        item["touched_ids"] = sorted(item.pop("elements"))
        item["cursor"] = fact["cursor"]
        item["can_undo"] = fact["inverse"] is not None and not _undo_changes(snap, fact)
        items.append(item)
    return {
        "items": items,
        "next_before": items[-1]["cursor"] if len(rows) > limit else None,
    }


def _invalid(detail):
    return BoardError(422, "invalid_operation", detail)


def _rect(bounds):
    if bounds is None:
        return None
    return {
        "x": bounds.min_x,
        "y": bounds.min_y,
        "width": bounds.width,
        "height": bounds.height,
    }


def _diff(expected, current):
    return [
        {
            "id": i,
            "expected_revision": expected.get(i),
            "current_revision": current.get(i),
        }
        for i in sorted(expected.keys() | current.keys())
        if (i in expected) != (i in current) or expected.get(i) != current.get(i)
    ]


def _element_conflict(changed, snap):
    for conflict in changed:
        element = snap.elements.get(conflict["id"])
        conflict["current"] = (
            {
                "type": element["type"],
                "bounds": _rect(element_bounds(element)),
                **({"text": element["text"]} if element["type"] == "text" else {}),
            }
            if element
            else None
        )
    return _conflict(changed)


def _conflict(changed):
    return BoardError(
        409,
        "element_conflict",
        "one or more elements changed",
        fields={"conflicts": changed, "retryable": True},
    )


def _unused_cluster(snap, namespace):
    if namespace in snap.clusters:
        raise _conflict(
            [
                {
                    "id": namespace,
                    "expected_revision": None,
                    "current_revision": snap.revisions[snap.clusters[namespace]],
                    "current": None,
                }
            ]
        )


def _explicit(snap, identifier, revision, *, add=False):
    if not isinstance(identifier, str) or not identifier or len(identifier) > 64:
        raise _invalid("expected an element ID")
    if not add and (type(revision) is not int or revision < 1):
        raise _invalid("expected a positive element revision")
    current = snap.revisions.get(identifier)
    if current != revision or (not add and identifier not in snap.elements):
        raise _element_conflict(
            [
                {
                    "id": identifier,
                    "expected_revision": revision,
                    "current_revision": current,
                }
            ],
            snap,
        )


def _restore(snap, identifier, revision):
    if not isinstance(identifier, str) or not 1 <= len(identifier) <= 64:
        raise _invalid("expected an element ID")
    if type(revision) is not int or revision < 1:
        raise _invalid("expected a positive tombstone revision")
    current = snap.revisions.get(identifier)
    if current != revision or identifier in snap.elements:
        error = _element_conflict(
            [
                {
                    "id": identifier,
                    "expected_revision": revision,
                    "current_revision": current,
                }
            ],
            snap,
        )
        error.body["fix"] = (
            "Read the current board and review the change before retrying restore."
        )
        raise error


def _split_moves(operations):
    edits, moves = [], []
    targets = set()
    for op in operations:
        if op["op"] != "move":
            edits.append(op)
            continue
        if set(op) != {"op", "id", "if_revision", "after", "before"}:
            raise _invalid("move requires target revision and before/after references")
        refs = [op]
        for key in ("after", "before"):
            ref = op[key]
            if ref is not None:
                if not isinstance(ref, dict) or set(ref) != {"id", "if_revision"}:
                    raise _invalid("move anchors require an ID and revision")
                refs.append(ref)
        for ref in refs:
            if not isinstance(ref["id"], str) or not 1 <= len(ref["id"]) <= 64:
                raise _invalid("expected an element ID")
            if type(ref["if_revision"]) is not int or ref["if_revision"] < 1:
                raise _invalid("expected a positive element revision")
        if (
            len(refs) < 2
            or len({ref["id"] for ref in refs}) != len(refs)
            or op["id"] in targets
        ):
            raise _invalid(
                "moves require distinct targets and at least one distinct anchor"
            )
        targets.add(op["id"])
        moves.append(op)
    return edits, moves


def _anchors(moves):
    return {
        move[key]
        for move in moves
        for key in ("after", "before")
        if move[key] is not None
    }


def _browser(snap, operations):
    edits = {}
    for op in operations:
        kind = op["op"]
        keys = {
            "add": {"op", "element"},
            "update": {"op", "id", "if_revision", "element"},
            "restore": {"op", "id", "if_revision", "element"},
            "delete": {"op", "id", "if_revision"},
        }
        if kind not in keys or set(op) != keys[kind]:
            raise _invalid(
                "browser operations must be element adds, updates, deletes or restores"
            )
        element = op.get("element")
        if kind != "delete" and not isinstance(element, dict):
            raise _invalid("expected an element object")
        identifier = element.get("id") if kind == "add" else op["id"]
        if kind == "restore":
            _restore(snap, identifier, op["if_revision"])
        else:
            _explicit(snap, identifier, op.get("if_revision"), add=kind == "add")
        if identifier in edits or (
            element is not None and element.get("id") != identifier
        ):
            raise _invalid("each operation must target one distinct element ID")
        edits[identifier] = element
    return edits


def _candidate(before, edits):
    deleted = {i for i, value in edits.items() if value is None}
    elements = {**before, **edits}
    try:
        scene, _ = canonical_scene(
            [
                unlink_deleted(value, deleted) if deleted else value
                for value in elements.values()
                if value is not None
            ]
        )
    except (TypeError, KeyError, ValueError, AttributeError) as exc:
        raise _invalid("invalid element or relationship fields") from exc
    return {e["id"]: e for e in scene}


def _intersects(element, envelope):
    area = element_bounds(element)
    return not (
        area.max_x < envelope.min_x
        or area.min_x > envelope.max_x
        or area.max_y < envelope.min_y
        or area.min_y > envelope.max_y
    )


@dataclass
class Candidate:
    after: dict[str, dict]
    seeds: set[str]
    envelope: Bounds | None = None
    # The compositor samples the full list to choose anchors, style and placement.
    composed: bool = False
    clusters: dict[str, str] = field(default_factory=dict)
    moves: list[dict] = field(default_factory=list)


def _context(snap, candidate, after):
    ids = closure(candidate.seeds, snap.elements, after)
    # A move writes the snapshot's element JSON, so it must still be current.
    ids.update(move["id"] for move in candidate.moves)
    if candidate.clusters:
        # A transient add/delete can change the allocator inventory without leaving live context.
        ids.update(snap.revisions)
    elif candidate.composed:
        ids.update(snap.elements)
    elif candidate.envelope is not None:
        neighbors = {
            i
            for i, element in snap.elements.items()
            if _intersects(element, candidate.envelope)
        }
        ids.update(closure(neighbors, snap.elements))
    return {i: snap.revisions.get(i) for i in ids}


def _merge(before, edits):
    return {i: value for i, value in {**before, **edits}.items() if value is not None}


def _commit(snap, candidate, actor, summary, *, undoing=None):
    moved = {move["id"] for move in candidate.moves}
    forward = {
        i: candidate.after.get(i)
        for i in dict.fromkeys([*snap.elements, *candidate.after])
        if i in moved or candidate.after.get(i) != snap.elements.get(i)
    }
    if not forward and not moved:
        raise _invalid("operation changes no elements")
    inverse = {i: snap.elements.get(i) for i in forward}
    expected = _context(snap, candidate, candidate.after)
    with storage._transaction(write=True) as db:
        current = _snapshot(db, snap.board["id"])
        for namespace in dict.fromkeys(candidate.clusters.values()):
            _unused_cluster(current, namespace)
        merged = _merge(current.elements, forward)
        changed = _diff(expected, _context(current, candidate, merged))
        if changed:
            if undoing:
                raise _undo_conflict(changed)
            if candidate.composed:
                raise BoardError(
                    409,
                    "placement_conflict",
                    "placement context changed twice",
                    fields={
                        "changed": changed,
                        "candidate_envelope": _rect(candidate.envelope),
                        "retryable": True,
                    },
                )
            for conflict in changed:
                identifier = conflict["id"]
                if (
                    identifier in candidate.after
                    and identifier in snap.revisions
                    and identifier not in snap.elements
                ):
                    _restore(current, identifier, snap.revisions[identifier])
            raise _element_conflict(changed, current)
        order, moves, inverse_moves = [], [], []
        if candidate.moves:
            requested = candidate.moves
            if undoing:
                changed = _undo_changes(current, undoing)
                if changed:
                    raise _undo_conflict(changed)
            else:
                requested = []
                for move in candidate.moves:
                    _explicit(current, move["id"], move["if_revision"])
                    normalized = {"id": move["id"]}
                    for key in ("after", "before"):
                        ref = move[key]
                        if ref is not None:
                            _explicit(current, ref["id"], ref["if_revision"])
                        normalized[key] = ref["id"] if ref is not None else None
                    requested.append(normalized)
                if (
                    moved - forward.keys()
                    or (moved | _anchors(requested)) - merged.keys()
                ):
                    raise _invalid("move targets and anchors must remain live")
            order, moves, inverse_moves = ordering.plan(
                list(dict.fromkeys([*current.revisions, *forward])),
                current.elements,
                merged,
                requested,
                undoing=undoing is not None,
            )
        if current.board["revision"] != snap.board["revision"]:
            canonical_scene(list(merged.values()))
        revisions = {i: (current.revisions.get(i) or 0) + 1 for i in forward}
        post = {
            i: revisions.get(i, current.revisions.get(i))
            for i in closure(set(forward), current.elements, merged)
            | _anchors(inverse_moves)
        }
        storage._prepare_activity_event(
            kind="board_updated",
            object_id=current.board["id"],
            occurred_at=storage._now(current.board["updated_at"]),
            author=actor,
            object_title=current.board["title"],
            revision=current.board["revision"] + 1,
            operation_id="0" * 32,
            change_summary=summary,
        )
        result = storage.append_operation(
            db,
            current.board,
            actor,
            summary,
            forward,
            inverse,
            revisions,
            post,
            candidate.clusters,
            moves,
            inverse_moves,
        )
        if moves:
            storage.persist_element_order(db, current.board["id"], order)
        occurred_at = db.execute(
            "SELECT occurred_at FROM board_operations WHERE cursor=?",
            (result["cursor"],),
        ).fetchone()[0]
        storage.append_activity_event(
            db,
            kind="board_updated",
            object_id=current.board["id"],
            occurred_at=occurred_at,
            author=actor,
            object_title=current.board["title"],
            revision=result["board_revision"],
            operation_id=result["operation_id"],
            change_summary=summary,
        )
    return {**result, "created_ids": [i for i in forward if i not in snap.revisions]}


def apply(board_id: str, actor: Author, operations: list[dict], summary: str) -> dict:
    if (
        not isinstance(operations, list)
        or not 1 <= len(operations) <= 1000
        or any(
            not isinstance(op, dict) or not isinstance(op.get("op"), str)
            for op in operations
        )
    ):
        raise _invalid("expected a nonempty targeted operation batch")
    summary = storage.validate_change_summary(summary)
    _require_author(actor)
    storage.validate_activity_author(actor, required=True)
    edits_and_clusters, moves = _split_moves(operations)
    for attempt in range(2):
        snap = _load(board_id)
        if actor.kind == "human":
            edits = _browser(snap, edits_and_clusters)
            candidate = Candidate(_candidate(snap.elements, edits), set(edits))
        else:
            candidate = (
                _agent(snap, edits_and_clusters)
                if edits_and_clusters
                else Candidate(snap.elements, set())
            )
        candidate.moves = moves
        try:
            return _commit(snap, candidate, actor, summary)
        except BoardError as exc:
            if exc.body["code"] != "placement_conflict" or attempt:
                raise
    raise AssertionError("placement retry exhausted")


def _undo_conflict(changed):
    return BoardError(
        409,
        "undo_conflict",
        "operation elements or relationships changed",
        fields={"changed": changed, "retryable": False},
    )


def _require_author(actor):
    if actor.kind not in {"human", "agent"}:
        raise BoardError(403, "forbidden", "unknown board actor kind")


def _undo_fact(db, board_id, operation_id):
    row = db.execute(
        "SELECT * FROM board_operations WHERE board_id=? AND id=?",
        (board_id, operation_id),
    ).fetchone()
    if row is None:
        raise BoardError(404, "operation_not_found", "operation was not found")
    fact = _fact(row)
    if fact["inverse"] is None:
        raise _undo_conflict([])
    return fact


def undo(board_id: str, actor: Author, operation_id: str) -> dict:
    _require_author(actor)
    storage.validate_activity_author(actor, required=True)
    with storage._transaction() as db:
        snap = _snapshot(db, board_id)
        fact = _undo_fact(db, board_id, operation_id)
    inverse = fact["inverse"]["elements"]
    if changed := _undo_changes(snap, fact):
        raise _undo_conflict(changed)
    for identifier, element in inverse.items():
        if element is not None and fact["forward"]["elements"][identifier] is None:
            _restore(snap, identifier, fact["revisions"][identifier])
    after = _candidate(snap.elements, inverse)
    envelope = (
        _check_agent_candidate(snap.elements, after, set())
        if actor.kind == "agent"
        else None
    )
    candidate = Candidate(after, set(inverse), envelope, moves=fact["inverse"]["moves"])
    summary = storage.validate_change_summary(f"undo: {fact['summary']}"[:500])
    return _commit(snap, candidate, actor, summary, undoing=fact)


_PATTERNS = frozenset(("flow", "stack", "cluster", "compare", "lanes"))
_ROLES = frozenset(("heading", "primary", "note", "decision", "risk", "muted"))
_SIDES = frozenset(("near", "inside", "after", "below"))
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_GEOMETRY = (
    "x",
    "y",
    "width",
    "height",
    "angle",
    "points",
    "startBinding",
    "endBinding",
    "containerId",
    "frameId",
)


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise _invalid("invalid semantic or element ID")
    return value


def _choice(value, choices):
    if not isinstance(value, str) or value not in choices:
        raise _invalid(f"expected one of {', '.join(sorted(choices))}")
    return value


def _text(value):
    if not isinstance(value, str) or len(value) > 2000:
        raise _invalid("expected text of at most 2000 characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _invalid("expected valid Unicode text") from exc
    return value


def _ids(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 1000:
        raise _invalid("expected a nonempty list of element IDs")
    ids = [_identifier(value) for value in values]
    if len(ids) != len(set(ids)):
        raise _invalid("IDs may not repeat")
    return ids


def _placement(op, scene, *, mandatory=False):
    sides = op.keys() & _SIDES
    if len(sides) != (1 if mandatory or sides else 0):
        raise _invalid("name one relative placement and its anchors")
    if sides:
        side = next(iter(sides))
        anchors = _ids(op[side])
        if not all(i in scene for i in anchors):
            raise _invalid("placement anchor does not exist")
        return {"side": side, "anchors": anchors}
    return None


def _card_fields(item):
    allowed = {"role", "shape", "lane"}
    if "role" in item:
        _choice(item["role"], _ROLES)
    if "shape" in item:
        _choice(item["shape"], ("rectangle", "ellipse", "diamond"))
    if "lane" in item and (type(item["lane"]) is not int or item["lane"] not in (0, 1)):
        raise _invalid("lane must be 0 or 1")
    return allowed


def _semantic_item(item, index):
    if not isinstance(item, dict):
        raise _invalid("invalid semantic item")
    kind = _choice(
        item.get("kind"),
        ("node", "note", "heading", "text", "container", "connection"),
    )
    allowed = {"id", "kind"}
    if kind == "connection":
        allowed |= {"from", "to", "label"}
        _identifier(item.get("from"))
        _identifier(item.get("to"))
        if "label" in item:
            _text(item["label"])
    else:
        allowed |= {"text", "parent"}
        _text(item.get("text"))
        if "parent" in item:
            _identifier(item["parent"])
        if kind == "container":
            allowed.add("pattern")
            if "pattern" in item:
                _choice(item["pattern"], _PATTERNS)
        else:
            allowed |= _card_fields(item)
    if item.keys() - allowed:
        raise _invalid("raw geometry or unsupported semantic fields")
    return {
        **item,
        "id": _identifier(
            item.get("id", f"connection_{index}" if kind == "connection" else None)
        ),
    }


def _check_semantic_parent(item, by_id):
    parents = {item["id"]}
    parent = item.get("parent")
    while parent:
        if parent in parents or by_id.get(parent, {}).get("kind") != "container":
            raise _invalid("invalid semantic container relationship")
        parents.add(parent)
        parent = by_id[parent].get("parent")


def _check_semantic_relationships(items):
    by_id = {item["id"]: item for item in items}
    if len(by_id) != len(items):
        raise _invalid("duplicate semantic IDs")
    for item in items:
        _check_semantic_parent(item, by_id)
        if item["kind"] == "connection" and (
            item["from"] == item["to"]
            or any(
                by_id.get(item[key], {}).get("kind") in (None, "connection")
                for key in ("from", "to")
            )
        ):
            raise _invalid("invalid connection endpoints")


def _cluster(op, scene):
    if op.keys() - ({"op", "id", "pattern", "items"} | _SIDES):
        raise _invalid("add_cluster accepts semantic items and relative placement only")
    identifier = _identifier(op.get("id"))
    pattern = _choice(op.get("pattern"), _PATTERNS)
    if not isinstance(op.get("items"), list) or not 1 <= len(op["items"]) <= 128:
        raise _invalid("expected 1–128 semantic items")
    items = [_semantic_item(item, index) for index, item in enumerate(op["items"])]
    _check_semantic_relationships(items)
    request = {"id": identifier, "pattern": pattern, "items": items}
    if placement := _placement(op, scene):
        request["placement"] = placement
    return request


def _envelope(before, after, identifiers):
    bounds = scene_bounds(
        [scene[i] for scene in (before, after) for i in identifiers if i in scene]
    )
    if bounds:
        return Bounds(
            bounds.min_x - 48, bounds.min_y - 48, bounds.max_x + 48, bounds.max_y + 48
        )
    return None


def _geometry(scene, ids):
    return {i: [scene[i].get(key) for key in _GEOMETRY] for i in ids if i in scene}


def _add_cluster_candidate(
    snap: Snapshot, request: dict, scene: dict[str, dict]
) -> tuple[dict[str, dict], set[str]]:
    result = compose_cluster(request, compose_context(scene.values()))
    elements = canonical_ids(
        result["elements"],
        snap.board["id"],
        request,
        chain(snap.elements.values(), scene.values()),
        reserved=snap.tombstones,
    )
    edits = {e["id"]: e for e in elements}
    return _candidate(scene, edits), set(edits)


def _transform_edit(kind: str, op: dict, scene: dict[str, dict]) -> tuple[dict, dict]:
    ids = _ids(op.get("ids"))
    revisions = op.get("if_revisions")
    if not isinstance(revisions, dict) or set(ids) != revisions.keys():
        raise _invalid("name a revision for every selected element")
    allowed = (
        {"op", "ids", "if_revisions", "pattern"}
        if kind == "tidy"
        else {"op", "ids", "if_revisions"} | _SIDES
    )
    if op.keys() - allowed:
        raise _invalid("unexpected transform fields")
    edit = {"op": kind, "ids": ids}
    if kind == "tidy":
        edit["pattern"] = _choice(op.get("pattern"), _PATTERNS)
    else:
        edit["placement"] = _placement(op, scene, mandatory=True)
    return edit, revisions


def _targeted_edit(kind: str, op: dict) -> tuple[dict, dict]:
    identifier = _identifier(op.get("id"))
    revisions = {identifier: op.get("if_revision")}
    edit = {"op": kind, "id": identifier}
    field = {"edit_text": "text", "restyle": "role"}.get(kind)
    if field:
        edit[field] = (
            _text(op.get(field))
            if kind == "edit_text"
            else _choice(op.get(field), _ROLES)
        )
    if op.keys() != set(edit) | {"if_revision"}:
        raise _invalid("unexpected edit fields")
    return edit, revisions


def _check_edit_revisions(snap, scene, seeds, revisions):
    for identifier, revision in revisions.items():
        _explicit(snap, identifier, revision)
        if identifier not in scene or identifier in seeds:
            raise _invalid("each batch target must be live and distinct")


def _compose_edit(edit, scene):
    result = compose_cluster(
        {"edit": edit, "existing": list(scene.values())},
        compose_context(scene.values()),
    )
    after = _candidate(scene, {e["id"]: e for e in result["elements"]})
    return after, result


def _text_geometry_changed(identifier, scene, after, result):
    peers = closure({identifier}, scene, after)
    return (
        result.get("geometryChanged", True)
        or _geometry(scene, peers) != _geometry(after, peers)
        or _envelope(scene, scene, peers) != _envelope(after, after, peers)
    )


def _edit_candidate(
    snap: Snapshot, kind: str, op: dict, scene: dict[str, dict], seeds: set[str]
) -> tuple[dict[str, dict], set[str], bool]:
    if kind in ("tidy", "move_relative"):
        edit, revisions = _transform_edit(kind, op, scene)
    else:
        edit, revisions = _targeted_edit(kind, op)
    _check_edit_revisions(snap, scene, seeds, revisions)
    ids = set(revisions)
    if kind == "delete":
        return _candidate(scene, {edit["id"]: None}), ids, False
    if kind == "edit_text":
        identifier = edit["id"]
        if scene[identifier]["type"] != "text" and not any(
            e.get("containerId") == identifier for e in scene.values()
        ):
            raise _invalid("text edit requires a text element or its container")
        after, result = _compose_edit(edit, scene)
        return after, ids, _text_geometry_changed(identifier, scene, after, result)
    after, _ = _compose_edit(edit, scene)
    return after, ids, kind in ("tidy", "move_relative")


def _agent(snap, operations):
    before = scene = snap.elements
    seeds = set()
    created = {}
    namespaces = set()
    composed = False
    for op in operations:
        kind = _choice(
            op["op"],
            ("add_cluster", "edit_text", "restyle", "tidy", "move_relative", "delete"),
        )
        if kind == "add_cluster":
            request = _cluster(op, scene)
            namespace = request["id"]
            _unused_cluster(snap, namespace)
            if namespace in namespaces:
                raise _invalid("duplicate cluster ID in batch")
            namespaces.add(namespace)
            scene, targets = _add_cluster_candidate(snap, request, scene)
            created.update(dict.fromkeys(targets, namespace))
            composed = True
        else:
            scene, targets, geometry_changed = _edit_candidate(
                snap, kind, op, scene, seeds
            )
            composed |= geometry_changed
        seeds.update(targets)
    modified = {
        i for i in before.keys() | scene.keys() if before.get(i) != scene.get(i)
    }
    envelope = _check_agent_candidate(before, scene, created.keys())
    return Candidate(scene, seeds | modified, envelope, composed, created)


def _check_agent_candidate(before, scene, created):
    modified = {
        i for i in before.keys() | scene.keys() if before.get(i) != scene.get(i)
    }
    groups = {
        element.get("customData", {}).get("board", {}).get("layoutGroupId")
        for view in (before, scene)
        for i in modified
        if (element := view.get(i))
    }
    groups.discard(None)
    candidate_ids = {
        i
        for i, e in scene.items()
        if i in modified
        or e.get("customData", {}).get("board", {}).get("layoutGroupId") in groups
    }
    # Fresh clusters were already gated by composeCluster. Check existing edits
    # (and their interactions with new clusters) through its existing-scene gate.
    if validate := candidate_ids - created:
        compose_cluster(
            {"validate": sorted(validate), "existing": list(scene.values())},
            compose_context(scene.values()),
        )
    if modified:
        render_png(list(scene.values()), candidate_ids=sorted(candidate_ids))
    return _envelope(before, scene, modified | (candidate_ids - created))
