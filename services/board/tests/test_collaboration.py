import builtins
import socket
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from threading import Barrier, local

import nm_core.db
import pytest
from nm_svc_board import collaboration as core
from nm_svc_board import migration, ordering, storage
from nm_svc_board.model import Author, BoardError
from test_board import arrow, frame, rectangle, text

HUMAN = Author("human")
AGENT = Author("agent", kind="agent")
SYNC_TIMEOUT = 10


def add(element):
    return {"op": "add", "element": element}


def update(element, revision=1):
    return {
        "op": "update",
        "id": element["id"],
        "if_revision": revision,
        "element": element,
    }


def delete(identifier, revision=1):
    return {"op": "delete", "id": identifier, "if_revision": revision}


@pytest.fixture
def board():
    migration.migrate()
    return core.create("v2", HUMAN)["id"]


def apply(board, *ops, actor=HUMAN):
    return core.apply(board, actor, list(ops), "edit board")


def state(board):
    with storage._transaction() as db:
        return (
            dict(storage._board(db, board)),
            [dict(r) for r in storage.element_rows(db, board).values()],
            core.operations_after(board, 0, 100),
        )


def snapshot(board):
    return {r["element"]["id"]: r for r in core.read(board)["elements"]}


@pytest.fixture
def no_write_io(monkeypatch):
    txn = storage._transaction
    status = local()

    @contextmanager
    def transaction(*, write=False, **kwargs):
        with txn(write=write, **kwargs) as db:
            status.write = write
            try:
                yield db
            finally:
                status.write = False

    def probe(function):
        def run(*args, **kwargs):
            assert not getattr(status, "write", False), function
            return function(*args, **kwargs)

        return run

    monkeypatch.setattr(storage, "_transaction", transaction)
    for owner, names in (
        (core, ["compose_cluster", "render_png"]),
        (migration, ["materialize_cluster", "render_png"]),
        (subprocess, ["Popen"]),
        (builtins, ["open"]),
        (socket, ["create_connection"]),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, probe(getattr(owner, name)))


def binding(identifier):
    return {"elementId": identifier, "focus": 0, "gap": 1, "fixedPoint": None}


def bound(identifier, kind):
    return {"id": identifier, "type": kind}


def layout(element):
    return dict(
        element, customData={"board": {"layoutGroupId": "cluster", "owner": "agent"}}
    )


@pytest.mark.parametrize(
    ("elements", "target", "expected"),
    [
        (
            [
                rectangle("card", boundElements=[bound("label", "text")]),
                text("label", containerId="card"),
            ],
            "card",
            {"card", "label"},
        ),
        (
            [
                rectangle("a", boundElements=[bound("link", "arrow")]),
                rectangle("b", x=220, boundElements=[bound("link", "arrow")]),
                arrow("link", startBinding=binding("a"), endBinding=binding("b")),
            ],
            "link",
            {"a", "b", "link"},
        ),
        (
            [frame("frame"), rectangle("child", frameId="frame")],
            "frame",
            {"frame", "child"},
        ),
        (
            [rectangle("a", groupIds=["group"]), rectangle("b", groupIds=["group"])],
            "a",
            {"a", "b"},
        ),
        ([layout(rectangle("a")), layout(rectangle("b"))], "a", {"a", "b"}),
    ],
)
def test_fixed_point_closure_and_delete(board, elements, target, expected):
    result = apply(board, *(add(element) for element in elements))
    assert set(core.operations_after(board, 0, 10)[0]["closure"]) == expected
    changed = apply(board, delete(target))
    assert changed["element_revisions"][target] == 2
    after = snapshot(board)
    assert target not in after
    assert set(after) == expected - {target}
    assert all(target not in element["relations"] for element in after.values())
    assert all(
        r["element"].get("customData", {}).get("board", {}).get("owner") is None
        for r in after.values()
    )
    undo = core.undo(board, HUMAN, changed["operation_id"])
    assert undo["element_revisions"][target] == 3
    assert set(snapshot(board)) == expected
    assert result["board_revision"] == 1


@pytest.mark.parametrize(
    ("mode", "wins"), [("disjoint", 2), ("same", 1), ("duplicate", 1), ("closure", 1)]
)
def test_two_connection_races(board, monkeypatch, mode, wins):
    a = rectangle("a", groupIds=["peer"] if mode == "closure" else [])
    b = rectangle("b", groupIds=a["groupIds"])
    if mode != "duplicate":
        apply(board, add(a), add(b))
    first = add(a) if mode == "duplicate" else update(dict(a, x=50))
    second = (
        add(a)
        if mode == "duplicate"
        else update(dict(a if mode == "same" else b, x=90))
    )
    before = core.read(board)
    barrier = Barrier(2, timeout=SYNC_TIMEOUT)
    original = core._commit

    def commit(*args, **kwargs):
        barrier.wait()
        return original(*args, **kwargs)

    def run(op):
        try:
            return apply(board, op)["cursor"]
        except BoardError as exc:
            return exc.body["code"]

    monkeypatch.setattr(core, "_commit", commit)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, (first, second)))
    after = core.read(board)
    assert results.count("element_conflict") == 2 - wins
    assert after["revision"] == before["revision"] + wins
    assert after["cursor"] == before["cursor"] + wins
    assert len(core.operations_after(board, before["cursor"], 10)) == wins
    if mode == "disjoint":
        assert [r["element"]["x"] for r in after["elements"]] == [50, 90]


def move(identifier, after, before, revision=1):
    return {
        "op": "move",
        "id": identifier,
        "if_revision": revision,
        "after": {"id": after, "if_revision": 1} if after else None,
        "before": {"id": before, "if_revision": 1} if before else None,
    }


@pytest.mark.parametrize("same", [False, True])
def test_move_race(board, monkeypatch, same):
    apply(board, *(add(rectangle(i)) for i in ("a", "b", "x", "y")))
    barrier = Barrier(2, timeout=SYNC_TIMEOUT)
    original = core._commit

    def commit(*args, **kwargs):
        barrier.wait()
        return original(*args, **kwargs)

    def run(identifier):
        try:
            return apply(board, move(identifier, "a", "b"))["element_revisions"]
        except BoardError as exc:
            return exc.body["code"]

    monkeypatch.setattr(core, "_commit", commit)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, ("x", "x" if same else "y")))
    assert results.count({"x": 2}) == 1, results
    assert ({"y": 2} if not same else "element_conflict") in results
    ids = list(snapshot(board))
    if same:
        assert ids == ["a", "x", "b", "y"]
    else:
        assert (ids[0], set(ids[1:-1]), ids[-1]) == ("a", {"x", "y"}, "b")
    assert [e["element"]["id"] for e in core.scene(board)["elements"]] == ids


def test_move_rejects_edit_committed_after_its_snapshot(board, monkeypatch):
    apply(board, *(add(rectangle(i)) for i in ("a", "x", "b")))
    original = core._commit

    def commit(snap, candidate, *args, **kwargs):
        if candidate.moves:
            monkeypatch.setattr(core, "_commit", original)
            apply(board, update(rectangle("x", x=77)))
        return original(snap, candidate, *args, **kwargs)

    monkeypatch.setattr(core, "_commit", commit)
    with pytest.raises(BoardError) as exc:
        apply(board, move("x", "b", None, 2))
    assert exc.value.body["code"] == "element_conflict"
    assert snapshot(board)["x"]["element"]["x"] == 77


CLUSTER = {
    "op": "add_cluster",
    "id": "cluster",
    "pattern": "stack",
    "items": [{"id": "note", "kind": "node", "text": "ready"}],
}


def test_move_facts_undo_and_append(board, no_write_io):
    initial = ["a", "x", "b", "y"]
    start = apply(board, *(add(rectangle(i)) for i in initial))
    with storage._transaction(write=True) as db:
        # Exercise the shipped map-only format, including selective undo.
        db.execute(
            "UPDATE board_operations SET forward_json=json_extract(forward_json,'$.elements'), inverse_json=json_extract(inverse_json,'$.elements') WHERE id=?",
            (start["operation_id"],),
        )
    assert core.operations_after(board, 0, 1)[0]["forward"]["moves"] == []
    result = apply(board, update(rectangle("x", x=30)), move("x", "y", None))
    assert result["element_revisions"] == {"x": 2}
    (fact,) = core.operations_after(board, start["cursor"], 10)
    assert core.delta(fact)["moves"] == [{"id": "x", "after": "y", "before": None}]
    assert (
        ordering.replay(initial, core.delta(fact)["moves"])
        == list(snapshot(board))
        == ["a", "b", "y", "x"]
    )
    history = core.history(board, 1, None)["items"][0]
    assert (
        history["touched_ids"] == ["x"]
        and history["can_undo"]
        and "moves" not in history
    )
    core.undo(board, HUMAN, result["operation_id"])
    assert list(snapshot(board)) == initial
    assert snapshot(board)["x"]["element"]["x"] == rectangle("x")["x"]
    again = apply(board, move("x", "y", None, 3), actor=AGENT)
    apply(board, update(rectangle("b", x=45)))
    with pytest.raises(BoardError) as error:
        core.undo(board, HUMAN, again["operation_id"])
    assert error.value.body["code"] == "undo_conflict"
    added = apply(board, CLUSTER, actor=AGENT)["created_ids"]
    assert added and list(snapshot(board)) == ["a", "b", "y", "x", *added]
    (legacy,) = core.operations_after(board, 0, 1)
    assert legacy["inverse"]["elements"] == dict.fromkeys(initial)


def test_move_batch_publishes_final_neighbors_and_replays_undo(board):
    initial = ["a", "b", "x", "y"]
    start = apply(board, *(add(rectangle(i)) for i in initial))
    moved = apply(board, move("a", "y", None), move("b", "y", None))
    (fact,) = core.operations_after(board, start["cursor"], 10)
    moves = core.delta(fact)["moves"]
    assert moves == [
        {"id": "b", "after": "y", "before": "a"},
        {"id": "a", "after": "b", "before": None},
    ]
    assert (
        ordering.replay(initial, moves) == list(snapshot(board)) == ["x", "y", "b", "a"]
    )
    core.undo(board, HUMAN, moved["operation_id"])
    assert list(snapshot(board)) == initial


def test_move_compacts_global_rowids(board):
    other = core.create("other", HUMAN)["id"]
    apply(other, add(rectangle("first")), add(rectangle("second")))
    apply(board, add(rectangle("a")), add(rectangle("b")))
    with storage._transaction(write=True) as db:
        db.execute(
            "UPDATE board_elements SET rowid=? WHERE board_id=? AND element_id='second'",
            (2**63 - 1, other),
        )
    apply(board, move("b", None, "a"))
    assert list(snapshot(board)) == ["b", "a"]
    assert list(snapshot(other)) == ["first", "second"]


@pytest.mark.parametrize("occupied", ["element", "tombstone", "layout"])
def test_agent_cluster_avoids_existing_browser_identities(board, occupied):
    seed = f"{board}\0cluster\0note:node\x000"
    candidate = "e_" + sha256(seed.encode()).hexdigest()[:40]
    browser_id = candidate if occupied != "layout" else "browser-card"
    human = rectangle(browser_id)
    if occupied == "layout":
        human["customData"] = {"board": {"layoutGroupId": "cluster"}}
    apply(board, add(human))
    if occupied == "tombstone":
        apply(board, delete(browser_id))

    result = apply(board, CLUSTER, actor=AGENT)
    scene = {
        row["element"]["id"]: row["element"] for row in core.read(board)["elements"]
    }
    generated = set(result["created_ids"])
    assert len(generated) == 2 and browser_id not in generated
    assert core.closure(generated, scene) == generated, (
        "agent joined a browser layout group"
    )
    if occupied != "tombstone":
        assert scene[browser_id] == human


@pytest.mark.parametrize("retry", ["sequential", "overlap", "tombstoned"])
def test_agent_cluster_identity_conflicts(board, monkeypatch, retry):
    # Human layout membership is not caller ownership, even if the names match.
    human = rectangle("human", customData={"board": {"layoutGroupId": "cluster"}})
    apply(board, add(human))

    def submit():
        try:
            return apply(board, CLUSTER, actor=AGENT)
        except BoardError as exc:
            assert exc.status == 409
            return exc.body

    if retry == "overlap":
        barrier = Barrier(2, timeout=SYNC_TIMEOUT)
        compose = core.compose_cluster

        def together(request, context):
            if request.get("id") == "cluster" and not getattr(
                worker, "composed", False
            ):
                worker.composed = True
                barrier.wait()
            return compose(request, context)

        worker = local()
        monkeypatch.setattr(core, "compose_cluster", together)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        assert sum("created_ids" in result for result in results) == 1, (
            "overlapping same-identity adds must create exactly one cluster"
        )
        winner, conflict = sorted(results, key=lambda result: "code" in result)
        assert core.scene(board)["revision"] == winner["board_revision"]
    else:
        winner = submit()
        if retry == "tombstoned":
            core.undo(board, AGENT, winner["operation_id"])
            migration.migrate()
        before = core.scene(board)
        conflict = submit()
        assert "created_ids" not in conflict, (
            "accepted cluster identity must not be reused"
        )
        assert core.scene(board) == before
    assert conflict["code"] == "element_conflict"
    assert conflict["retryable"] is True
    assert conflict["conflicts"] == [
        {
            "id": "cluster",
            "current": None,
            "expected_revision": None,
            "current_revision": 2 if retry == "tombstoned" else 1,
        }
    ]


@pytest.mark.parametrize("recover", ["undo", "restore"])
@pytest.mark.parametrize("domain", ["native", "layout"])
def test_cluster_reserves_deleted_membership(board, monkeypatch, domain, recover):
    native_group = (
        "g_" + sha256(f"{board}\0cluster\0cluster:pair".encode()).hexdigest()[:40]
    )
    original = rectangle("browser", x=1000)
    if domain == "native":
        original["groupIds"] = [native_group]
        compose = core.compose_cluster

        def with_native_group(request, context):
            # Native groups are compositor output in migration, but not agent input.
            if request.get("id") == "cluster":
                request = dict(
                    request,
                    items=[
                        *request["items"],
                        {
                            "id": "pair",
                            "kind": "group",
                            "members": ["note"],
                        },
                    ],
                )
            return compose(request, context)

        monkeypatch.setattr(core, "compose_cluster", with_native_group)
    else:
        original["customData"] = {"board": {"layoutGroupId": "cluster"}}
    apply(board, add(original))
    deleted = apply(board, delete("browser"))
    assert not snapshot(board)
    migration.migrate()
    result = apply(board, CLUSTER, actor=AGENT)
    if domain == "native":
        members = [
            snapshot(board)[i]["element"]["groupIds"] for i in result["created_ids"]
        ]
        assert all(ids and native_group not in ids for ids in members), (
            "native tombstone claim was reused"
        )
    else:
        assert all(
            snapshot(board)[i]["element"]["customData"]["board"]["layoutGroupId"]
            != "cluster"
            for i in result["created_ids"]
        ), "layout tombstone claim was reused"
    migration.migrate()
    restore = dict(update(original, 2), op="restore")
    before = core.scene(board)
    with pytest.raises(BoardError) as stale:
        apply(board, dict(restore, if_revision=1))
    assert stale.value.body["code"] == "element_conflict"
    assert core.scene(board) == before
    if recover == "undo":
        restored = core.undo(board, HUMAN, deleted["operation_id"])
    else:
        restored = apply(board, restore)
    assert restored["element_revisions"] == {"browser": 3}
    assert snapshot(board)["browser"]["element"] == original
    before = core.scene(board)
    with pytest.raises(BoardError) as duplicate:
        apply(board, restore)
    assert duplicate.value.body["code"] == "element_conflict"
    assert core.scene(board) == before


@pytest.mark.parametrize("interruptions", [1, 2])
def test_placement_recomposes_once_or_reports_exact_context(
    board, monkeypatch, no_write_io, interruptions
):
    original = core.compose_cluster
    calls = []

    def compose(request, context):
        result = original(request, context)
        if "items" in request:
            calls.append(result)
            if len(calls) <= interruptions:
                bounds = result["bounds"]
                apply(
                    board,
                    add(rectangle(f"race{len(calls)}", x=bounds["x"], y=bounds["y"])),
                )
        return result

    monkeypatch.setattr(core, "compose_cluster", compose)
    if interruptions == 1:
        assert apply(board, CLUSTER, actor=AGENT)["board_revision"] == 2
    else:
        with pytest.raises(BoardError) as fail:
            apply(board, CLUSTER, actor=AGENT)
        assert fail.value.body == {
            "code": "placement_conflict",
            "detail": "placement context changed twice",
            "retryable": True,
            "changed": [
                {"id": "race2", "expected_revision": None, "current_revision": 1}
            ],
            "candidate_envelope": core._rect(
                core._envelope(
                    {},
                    {e["id"]: e for e in calls[1]["elements"]},
                    {e["id"] for e in calls[1]["elements"]},
                )
            ),
        }
        assert set(snapshot(board)) == {"race1", "race2"}
        assert core.read(board)["revision"] == core.read(board)["cursor"] == 2
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("case", "composed"),
    [
        ("neutral", False),
        ("wrap", True),
        ("container", True),
        ("endpoint", True),
        ("reroute", True),
        ("envelope", True),
    ],
)
def test_text_route_checks_complete_geometry(board, monkeypatch, case, composed):
    label = text("label", value="a", containerId="card")
    card = rectangle(
        "card", boundElements=[bound("label", "text"), bound("link", "arrow")]
    )
    shaft = arrow("link", startBinding=binding("card"))
    apply(board, add(card), add(label), add(shaft))
    edits = {
        "neutral": [dict(label, text="b")],
        "wrap": [dict(label, text="b\nc")],
        "container": [dict(label, text="b"), dict(card, width=180)],
        "endpoint": [
            dict(label, text="b"),
            dict(shaft, startBinding=dict(binding("card"), gap=2)),
        ],
        "reroute": [
            dict(label, text="b"),
            dict(shaft, points=[[0, 0], [40, 30], [100, 60]]),
        ],
        "envelope": [dict(label, text="b", x=180)],
    }[case]
    monkeypatch.setattr(
        core,
        "compose_cluster",
        lambda request, context: (
            {"elements": edits, "geometryChanged": case == "wrap"}
            if "edit" in request
            else {}
        ),
    )
    monkeypatch.setattr(core, "render_png", lambda *args, **kwargs: None)
    original = core._commit
    routes = []

    def commit(snap, candidate, *args, **kwargs):
        routes.append(candidate.composed)
        return original(snap, candidate, *args, **kwargs)

    monkeypatch.setattr(core, "_commit", commit)
    apply(
        board,
        {"op": "edit_text", "id": "label", "if_revision": 1, "text": "b"},
        actor=AGENT,
    )
    assert routes == [composed]


def test_browser_policy_is_structural_and_agent_cannot_bypass(board, no_write_io):
    wide = rectangle("wide", width=500, height=50)
    apply(
        board, add(wide), add(rectangle("overlap", x=30)), add(arrow("partial", x=220))
    )
    before = state(board)
    with pytest.raises(BoardError, match="browser|semantic|expected") as bypass:
        apply(board, update(dict(wide, x=20)), actor=AGENT)
    assert bypass.value.body["code"] == "invalid_operation"
    with pytest.raises(BoardError) as quality:
        apply(
            board,
            {"op": "restyle", "id": "wide", "if_revision": 1, "role": "note"},
            actor=AGENT,
        )
    assert quality.value.body["code"] == "layout_quality_failed"
    assert {
        "metric": "node_aspect",
        "ids": ["wide"],
        "actual": 10,
        "minimum": 1,
        "maximum": 4,
    } in quality.value.body["metrics"]
    assert state(board) == before


def test_inverse_facts_and_unrelated_undo(board):
    first = apply(board, add(rectangle("a")))
    apply(board, add(rectangle("b")))
    result = core.undo(board, HUMAN, first["operation_id"])
    assert set(snapshot(board)) == {"b"}
    fact = core.operations_after(board, first["cursor"] + 1, 10)[0]
    assert fact["revisions"] == fact["closure"] == {"a": 2}
    assert fact["forward"] == {"elements": {"a": None}, "moves": []}
    assert fact["inverse"]["elements"]["a"]["id"] == "a"
    core.undo(board, HUMAN, result["operation_id"])
    assert snapshot(board)["a"]["revision"] == 3


@pytest.mark.parametrize("kind", ["touched", "closure", "tombstone"])
def test_undo_conflict_does_not_write(board, kind):
    a = rectangle("a", groupIds=["group"])
    first = apply(board, add(a))
    if kind == "touched":
        apply(board, update(dict(a, x=70)))
    elif kind == "closure":
        apply(board, add(rectangle("b", groupIds=["group"])))
    else:
        first = apply(board, delete("a"))
        restored = core.undo(board, HUMAN, first["operation_id"])
        apply(board, delete("a", restored["element_revisions"]["a"]))
    before = state(board)
    with pytest.raises(BoardError) as error:
        core.undo(board, HUMAN, first["operation_id"])
    assert error.value.body["code"] == "undo_conflict"
    assert error.value.body["changed"][0]["id"] == ("b" if kind == "closure" else "a")
    assert state(board) == before


@pytest.mark.parametrize(
    "failure", ["extent", "closure", "render", "database", "busy", "tombstone"]
)
def test_rollback_is_exact(board, monkeypatch, no_write_io, failure):
    apply(board, add(rectangle("old")), add(rectangle("a")))
    apply(board, delete("old"))
    before = state(board)
    if failure == "database":
        original = storage.append_operation

        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise sqlite3.IntegrityError("forced rollback after all writes")

        monkeypatch.setattr(storage, "append_operation", fail)
        with pytest.raises(sqlite3.IntegrityError):
            apply(board, add(rectangle("fresh")))
    elif failure == "render":

        def fail(*args, **kwargs):
            raise BoardError(503, "render_unavailable", "forced render failure")

        monkeypatch.setattr(core, "render_png", fail)
        with pytest.raises(BoardError, match="forced render failure"):
            apply(board, CLUSTER, actor=AGENT)
    elif failure == "busy":
        monkeypatch.setattr(nm_core.db, "BUSY_TIMEOUT", 0.005)
        # Release the writer lock before draining the worker if the guard fails.
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            pytest.raises(nm_core.db.DatabaseBusy),
            storage._transaction(write=True),
        ):
            future = pool.submit(apply, board, add(rectangle("fresh")))
            future.result(timeout=SYNC_TIMEOUT)
    else:
        e = {
            "extent": rectangle("distant", x=4050),
            "closure": text("dangling", containerId="missing"),
            "tombstone": rectangle("old"),
        }[failure]
        with pytest.raises(BoardError) as error:
            apply(board, add(e))
        assert (
            error.value.body["code"]
            == {
                "extent": "board_too_large",
                "closure": "invalid_scene",
                "tombstone": "element_conflict",
            }[failure]
        )
    assert state(board) == before


@pytest.mark.parametrize(
    "value, composed", [("ba", False), ("a longer card label\nwith two lines", True)]
)
def test_production_font_proves_neutral_or_reflows(
    board, monkeypatch, no_write_io, value, composed
):
    cluster = {**CLUSTER, "items": [{"id": "note", "kind": "node", "text": "ab"}]}
    apply(board, cluster, actor=AGENT)
    original = core._commit
    routes = []

    def record(snap, candidate, *args, **kwargs):
        routes.append(candidate.composed)
        return original(snap, candidate, *args, **kwargs)

    monkeypatch.setattr(core, "_commit", record)
    label = next(r for r in snapshot(board).values() if r["element"]["type"] == "text")
    apply(
        board,
        {
            "op": "edit_text",
            "id": label["element"]["id"],
            "if_revision": label["revision"],
            "text": value,
        },
        actor=AGENT,
    )
    assert routes == [composed]


def test_frame_membership_checks_both_closures(board, monkeypatch):
    apply(
        board,
        add(frame("old")),
        add(frame("new", x=300)),
        add(rectangle("child", frameId="old")),
    )
    first = core._commit

    def race(snap, candidate, actor, summary, **kwargs):
        monkeypatch.setattr(core, "_commit", first)
        apply(board, update(frame("new", x=301)))
        return first(snap, candidate, actor, summary, **kwargs)

    monkeypatch.setattr(core, "_commit", race)
    with pytest.raises(BoardError) as rejected:
        apply(board, update(rectangle("child", x=320, frameId="new")))
    assert rejected.value.body["conflicts"][0]["id"] == "new"
    assert snapshot(board)["child"]["element"]["frameId"] == "old"
    assert core.read(board)["cursor"] == 2


def test_deleted_group_member_cannot_undo_after_surviving_peer_changes(board):
    a = rectangle("a", groupIds=["group"])
    b = rectangle("b", groupIds=["group"])
    apply(board, add(a), add(b))
    deleted = apply(board, delete("a"))
    assert core.operations_after(board, 1, 10)[0]["closure"] == {"a": 2, "b": 1}
    apply(board, update(dict(b, x=40)))
    before = state(board)
    with pytest.raises(BoardError) as rejected:
        core.undo(board, HUMAN, deleted["operation_id"])
    assert rejected.value.body["changed"][0]["id"] == "b"
    assert state(board) == before


def test_restore_matches_selective_undo_and_retains_row_order(board):
    original = rectangle("a")
    other = core.create("other", HUMAN)["id"]
    for identifier in (board, other):
        apply(identifier, add(original), add(rectangle("b", x=300)))
    apply(board, delete("a"))
    removed = apply(other, {"op": "delete", "id": "a", "if_revision": 1}, actor=AGENT)
    request = dict(update(original, 2), op="restore")
    assert core.scene(board)["tombstones"] == [
        {"id": "a", "revision": 2, "position": 0}
    ]
    apply(board, request)
    core.undo(other, AGENT, removed["operation_id"])
    for identifier in (board, other):
        assert list(snapshot(identifier)) == ["a", "b"]
        assert snapshot(identifier)["a"]["revision"] == 3
    assert [r["element"] for r in snapshot(board).values()] == [
        r["element"] for r in snapshot(other).values()
    ]
    apply(
        board,
        {"op": "restyle", "id": "a", "if_revision": 3, "role": "note"},
        actor=AGENT,
    )
    before = state(board)
    with pytest.raises(BoardError) as error:
        apply(board, request)
    assert error.value.status == 409
    assert error.value.body["fix"]
    assert error.value.body["conflicts"][0]["current_revision"] == 4
    assert state(board) == before


def test_scene_retains_freehand_and_compact_read_uses_same_cursor(board):
    from test_board import freedraw

    apply(board, add(freedraw(pressures=[0.3, 0.8], simulatePressure=False)))
    scene = core.scene(board)
    stroke = scene["elements"][0]["element"]
    assert stroke["points"] and "pressures" in stroke
    assert core.read(board) == core.compact(scene)
    assert "points" not in core.read(board)["elements"][0]["element"]
