import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from nm_svc_board import collaboration, migration, storage
from nm_svc_board.app import app
from nm_svc_board.model import BoardError
from test_board import frame, rectangle, text
from test_collaboration import AGENT, HUMAN, bound, no_write_io  # noqa: F401


@pytest.fixture
def v1():
    with storage._transaction(write=True) as db:
        migration._run(db, migration._V1_SCHEMA)


def old_board(title="board", elements=None, turn=None, semantic=False):
    board_id, now = uuid4().hex, storage._now()
    document = {"format": "board/v1", "items": []}
    if semantic:
        document["items"].append(
            {
                "kind": "node",
                "id": "note",
                "label": "café λ",
                "shape": "box",
                "parent": "root",
            }
        )
    events = [("board_created", HUMAN, "")]
    if elements:
        events.append(("human_saved", HUMAN, ""))
    if turn:
        events.append(("agent_handoff", HUMAN, ""))
    if turn in {"active", "finished"}:
        events.append(("agent_claimed", AGENT, ""))
    if semantic:
        events.append(("agent_applied", AGENT, "saved semantic note"))
    if turn == "finished":
        events.append(("agent_finished", AGENT, "finished facts"))
    with storage._transaction(write=True) as db:
        storage._insert(
            db,
            "boards",
            {
                "id": board_id,
                "title": title,
                "version": len(events),
                "human_scene_json": storage._json(elements or []),
                "structure_json": storage._json(document),
                "layout_json": '{"anchor":null,"items":[],"bounds":null}',
                "created_at": now,
                "updated_at": now,
                "created_by": HUMAN.name,
                "updated_by": events[-1][1].name,
            },
        )
        if turn:
            storage._insert(
                db,
                "board_turns",
                {
                    "id": board_id,
                    "board_id": board_id,
                    "state": turn,
                    "agent_name": AGENT.name if turn != "waiting" else None,
                    "base_version": 1,
                    "base_structure_json": '{"format":"board/v1","items":[]}',
                    "base_layout_json": "{}",
                    "last_version": len(events),
                    "created_at": now,
                },
            )
        for version, (kind, actor, summary) in enumerate(events, 1):
            storage._insert(
                db,
                "board_events",
                {
                    "board_id": board_id,
                    "version": version,
                    "kind": kind,
                    "actor_kind": actor.kind,
                    "actor_name": actor.name,
                    "summary": summary,
                    "occurred_at": now,
                },
            )
    return board_id


def contents(tables):
    with closing(storage._connection()) as db:
        return {
            table: [
                dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]
            for table in tables
        }


def test_migration_matrix_preserves_elements_urls_history_and_renders(v1, monkeypatch):
    human = [
        frame("frame", width=400, height=300),
        rectangle(
            "card",
            x=40,
            y=40,
            width=160,
            height=80,
            frameId="frame",
            groupIds=["group"],
            boundElements=[bound("label", "text")],
        ),
        text(
            "label",
            value="café λ",
            x=60,
            y=64,
            frameId="frame",
            groupIds=["group"],
            containerId="card",
        ),
    ]
    boards = {
        old_board("empty"): ([], False, False),
        old_board("human only", human): (human, False, False),
        old_board("semantic only", turn="finished", semantic=True): ([], True, False),
        old_board("mixed café", human, turn="active", semantic=True): (
            human,
            True,
            True,
        ),
        old_board("waiting", turn="waiting"): ([], False, True),
        old_board("active", turn="active"): ([], False, True),
    }
    before = contents(migration._V1_TABLES)
    composes, pngs = [], []
    original_compose, original_render = (
        migration.materialize_cluster,
        migration.render_png,
    )

    def compose(request, context):
        composes.append(request["id"])
        return original_compose(request, context)

    def render(*args, **kwargs):
        png, warnings = original_render(*args, **kwargs)
        pngs.append(png)
        return png, warnings

    monkeypatch.setattr(migration, "materialize_cluster", compose)
    monkeypatch.setattr(migration, "render_png", render)
    with TestClient(app) as client:
        assert client.get("/board/healthz").status_code == 200
        assert client.get("/board/api/boards").json()["total"] == len(boards)
    assert len(composes) == 2
    assert len(pngs) == len(boards) and all(
        png.startswith(b"\x89PNG\r\n\x1a\n") for png in pngs
    )
    assert all(png[16:24] != bytes(8) for png in pngs)
    old_events = before["board_events"]
    for board_id, (human_elements, semantic, upgraded) in boards.items():
        board = collaboration.read(board_id)
        assert board["render_url"].startswith(
            f"/board/api/boards/{board_id}/render.png?version="
        )
        scene = [r["element"] for r in board["elements"]]
        assert scene[: len(human_elements)] == human_elements
        generated = scene[len(human_elements) :]
        assert len(generated) == (2 if semantic else 0)
        assert all(
            e["customData"]["board"]["semanticId"] == "note" and not e["locked"]
            for e in generated
        )
        if semantic:
            assert any(e.get("text") == "café λ" for e in generated)
        facts = collaboration.operations_after(board_id, 0, 100)
        assert {fact["id"] for fact in facts if fact["id"].startswith("v1_event_")} == {
            f"v1_event_{event['id']}"
            for event in old_events
            if event["board_id"] == board_id
        }
        assert sum(
            fact["summary"] == "collaboration model upgraded" for fact in facts
        ) == int(upgraded)
        assert all(fact["inverse"] is None for fact in facts)
        with pytest.raises(BoardError) as undo:
            collaboration.undo(board_id, HUMAN, facts[0]["id"])
        assert undo.value.body["code"] == "undo_conflict"
    with closing(storage._connection()) as db:
        assert {
            row["name"]
            for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
            )
        } == set(storage.ELEMENT_TABLES)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    after = contents(storage.ELEMENT_TABLES)
    migration.migrate()
    assert contents(storage.ELEMENT_TABLES) == after
    assert len(composes) == 2 and len(pngs) == len(boards)
    with TestClient(app):
        assert contents(storage.ELEMENT_TABLES) == after


@pytest.mark.parametrize("failure", ("validation", "swap", "source_changed"))
def test_failure_leaves_v1_tables_and_resumes_deterministically(
    v1,
    monkeypatch,
    no_write_io,  # noqa: F811
    failure,
):
    board_id = old_board("staged", turn="finished", semantic=True)
    before = contents(migration._V1_TABLES)
    migration._known()  # materialize signatures before injecting a cutover failure
    with monkeypatch.context() as patch:
        if failure == "validation":
            patch.setattr(
                migration, "render_png", lambda *args, **kwargs: (b"not-png", [])
            )
        elif failure == "swap":

            def interrupted_install(db):
                db.execute("DROP TABLE board_changes")
                raise sqlite3.OperationalError("forced swap failure")

            patch.setattr(migration, "_install", interrupted_install)
        else:
            validate = migration._validate_staged

            def write_after_validation(*args):
                validate(*args)
                with storage._transaction(write=True) as db:
                    db.execute(
                        "UPDATE boards SET title=? WHERE id=?", ("concurrent", board_id)
                    )

            patch.setattr(migration, "_validate_staged", write_after_validation)
        with pytest.raises((BoardError, sqlite3.OperationalError)) as error:
            migration.migrate()
    assert (
        "PNG"
        if failure == "validation"
        else "swap"
        if failure == "swap"
        else "changed during migration"
    ) in str(error.value)
    after = contents(migration._V1_TABLES)
    if failure == "source_changed":
        assert after.pop("boards")[0]["title"] == "concurrent"
        before.pop("boards")
    assert after == before
    staged = contents([migration._STAGE + "board_elements"])
    migration.migrate()
    assert (
        contents(["board_elements"])["board_elements"]
        == staged[migration._STAGE + "board_elements"]
    )
    assert len(collaboration.read(board_id)["elements"]) == 2


@pytest.mark.parametrize("extra", ("unknown", "partial_stage", "mixed", "trigger"))
def test_unknown_and_mixed_schemas_fail_closed(v1, extra):
    old_board()
    with storage._transaction(write=True) as db:
        if extra == "unknown":
            db.execute("ALTER TABLE boards ADD COLUMN mystery INTEGER")
        elif extra == "partial_stage":
            db.execute("CREATE TABLE v2_stage_boards (id TEXT)")
        elif extra == "mixed":
            db.execute("CREATE TABLE board_elements (id TEXT)")
        else:
            db.execute(
                "CREATE TRIGGER surprise AFTER UPDATE ON boards BEGIN SELECT 1; END"
            )
        schema = migration._schema(db)
    before = contents(migration._V1_TABLES)
    assert contents(migration._V1_TABLES) == before
    with closing(storage._connection()) as db:
        assert migration._schema(db) == schema


def test_v1_initializes_only_v1_and_v2_schema_is_noop(v1):
    with closing(storage._connection()) as db:
        assert migration._schema(db) == migration._known()[0]
    migration.migrate()
    with closing(storage._connection()) as observer:
        columns = {
            row["name"]: row for row in observer.execute("PRAGMA table_info(boards)")
        }
        column = columns["legacy_group_facts_json"]
        assert (column["type"], column["notnull"], column["dflt_value"]) == (
            "TEXT",
            1,
            "'{}'",
        )
        token = observer.execute("PRAGMA data_version").fetchone()[0]
        migration.migrate()
        assert observer.execute("PRAGMA data_version").fetchone()[0] == token
