import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from nm_core import runs
from nm_core.manifest import load_manifest
from nm_core.runs import Runs
from nm_svc_board import collaboration, migration, storage
from nm_svc_board.app import app
from nm_svc_board.model import BoardError
from test_board import frame, rectangle, text

SERVICE = Path(__file__).resolve().parents[1]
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
            f"/board/api/boards/{board_id}/render.png?revision="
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
        } - set(runs.SCHEMA_OBJECTS) == set(storage.ELEMENT_TABLES) | {
            "activity_events"
        }
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    after = contents(storage.ELEMENT_TABLES)
    migration.migrate()
    assert contents(storage.ELEMENT_TABLES) == after
    assert len(composes) == 2 and len(pngs) == len(boards)
    with TestClient(app):
        assert contents(storage.ELEMENT_TABLES) == after

    for board_id in boards:
        marks = collaboration.scene(board_id)["elements"]
        if len(marks) > 1:
            first, last = marks[0], marks[-1]
            collaboration.apply(
                board_id,
                HUMAN,
                [
                    {
                        "op": "move",
                        "id": first["element"]["id"],
                        "if_revision": first["revision"],
                        "after": {
                            "id": last["element"]["id"],
                            "if_revision": last["revision"],
                        },
                        "before": None,
                    }
                ],
                "move migrated mark",
            )
            migration.migrate()
            assert [
                row["element"] for row in collaboration.scene(board_id)["elements"]
            ] == [row["element"] for row in [*marks[1:], first]]
            break
    else:
        pytest.fail("expected multiple migrated elements")


@pytest.mark.parametrize("failure", ("validation", "swap", "source_changed"))
def test_failure_leaves_v1_tables_and_resumes_deterministically(
    v1,
    monkeypatch,
    no_write_io,  # noqa: F811
    capsys,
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
                raise sqlite3.OperationalError(f"forced swap failure for {board_id}")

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
        with (
            pytest.raises(
                (BoardError, RuntimeError, sqlite3.OperationalError)
            ) as error,
            TestClient(app),
        ):
            pytest.fail("lifespan yielded after failed migration")
    assert (
        "PNG"
        if failure == "validation"
        else "board migration failed"
        if failure == "swap"
        else "changed during migration"
    ) in str(error.value)
    log = Path(os.environ["NM_LOG_DIR"]) / "board.log"
    written = log.read_text() if log.exists() else ""
    assert board_id not in str(error.value) + capsys.readouterr().err + written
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
    with (
        pytest.raises(BoardError, match="^unrecognized board database schema$"),
        TestClient(app),
    ):
        pytest.fail("lifespan yielded with an unrecognized schema")
    assert contents(migration._V1_TABLES) == before
    with closing(storage._connection()) as db:
        assert migration._schema(db) == schema


def test_v1_initializes_only_v1_and_v4_schema_is_noop(v1):
    with closing(storage._connection()) as db:
        assert migration._schema(db) == migration._known().v1
    migration.migrate()
    with closing(storage._connection()) as observer:
        assert migration._schema(observer) == migration._known().v4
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


ABSENT_BOARD = "f" * 32


def orphan_history(db, count):
    entries = []
    for i in range(count):
        table = "board_events" if i % 2 else "board_changes"
        values = {
            "id": 28 + i,
            "board_id": ABSENT_BOARD,
            "version": i + 1,
            "kind": "board_created",
            "actor_kind": "human",
            "actor_name": "PRIVATE_ORPHAN_ACTOR",
            "summary": "PRIVATE_ORPHAN_TEXT",
            "occurred_at": "2026-01-01T00:00:00Z",
        }
        if table == "board_changes":
            values["turn_state"] = "human"
        storage._insert(db, table, values)
        entries.append(
            {key: values[key] for key in ("id", "board_id")} | {"table": table}
        )
    return sorted(entries, key=lambda entry: (entry["table"], entry["id"]))


def seed_orphans(count):
    # Model the legacy FK-off writer only on the isolated fixture.
    with (
        closing(
            sqlite3.connect(Path(os.environ["NM_DATA_DIR"]) / "board/board.db")
        ) as db,
        db,
    ):
        db.execute("PRAGMA foreign_keys = OFF")
        return orphan_history(db, count)


@pytest.mark.parametrize("count", (2, 50, 51))
def test_preexisting_orphan_history(v1, count, capsys, monkeypatch):
    board_id = old_board()
    expected = seed_orphans(count)
    before = contents(migration._V1_TABLES)
    if count == 51:
        connect = storage._connection
        statements = []

        def trace(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(storage, "_connection", trace)
            with pytest.raises(BoardError, match="^orphan_history_limit$"):
                migration.migrate()
        assert not any(
            sql.lstrip()
            .upper()
            .startswith(("DELETE", "INSERT", "UPDATE", "CREATE", "DROP", "ALTER"))
            for sql in statements
        ), "reject over the aggregate cap before any write"
        assert contents(migration._V1_TABLES) == before
        with closing(storage._connection()) as db:
            assert migration._schema(db) == migration._known().v1
        assert capsys.readouterr() == ("", "")
        return
    try:
        cleanup = migration.migrate()
    except sqlite3.IntegrityError:
        pytest.fail(
            "pre-existing orphan history must not block v2 cutover", pytrace=False
        )
    assert cleanup == expected
    after = contents(storage.ELEMENT_TABLES)
    assert [(op["board_id"], op["summary"]) for op in after["board_operations"]] == [
        (board_id, "board created"),
    ]
    with closing(storage._connection()) as db:
        assert migration._schema(db) == migration._known().v4
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert migration.migrate() == []
    assert contents(storage.ELEMENT_TABLES) == after


@pytest.mark.parametrize(
    "failure", ("installed schema did not match v3", "integrity_check", "foreign_keys")
)
def test_startup_rolls_back_cutover_on_verification_failure(
    v1, monkeypatch, capsys, failure
):
    board = old_board()
    seed_orphans(2)
    before = contents(migration._V1_TABLES)
    install = migration._install

    def corrupt_install(db):
        assert db.in_transaction
        assert not db.execute("PRAGMA foreign_key_check").fetchall(), (
            "cleanup must precede installation"
        )
        install(db)
        if failure == "installed schema did not match v3":
            db.execute("DROP INDEX board_operations_board_cursor")
        elif failure == "integrity_check":
            db.execute("PRAGMA ignore_check_constraints = ON")
            db.execute("UPDATE boards SET revision=-1 WHERE id=?", (board,))
            db.execute("PRAGMA ignore_check_constraints = OFF")
        else:
            db.execute("PRAGMA defer_foreign_keys = ON")
            db.execute(
                "UPDATE board_operations SET board_id=? WHERE board_id=?",
                (ABSENT_BOARD, board),
            )

    monkeypatch.setattr(migration, "_install", corrupt_install)
    with pytest.raises(BoardError, match=f"^{failure}$"), TestClient(app):
        pytest.fail("lifespan yielded after failed cutover verification")
    assert capsys.readouterr() == ("", "")
    assert contents(migration._V1_TABLES) == before
    with closing(storage._connection()) as db:
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert len(db.execute("PRAGMA foreign_key_check").fetchall()) == 2


@pytest.mark.parametrize("failure", ("integrity_check", "foreign_keys"))
def test_startup_refuses_invalid_v2(v1, capsys, failure):
    board = old_board()
    migration.migrate()
    path = Path(os.environ["NM_DATA_DIR"]) / "board/board.db"
    with closing(sqlite3.connect(path)) as db, db:
        if failure == "integrity_check":
            db.execute("PRAGMA ignore_check_constraints = ON")
            db.execute("UPDATE boards SET revision=-1 WHERE id=?", (board,))
        else:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("UPDATE board_operations SET board_id=?", (ABSENT_BOARD,))
    with pytest.raises(BoardError, match=f"^{failure}$"), TestClient(app):
        pytest.fail("lifespan yielded with an invalid v2 database")
    assert capsys.readouterr() == ("", "")


def test_startup_logs_v1_cleanup_and_v4_noop_before_serving(v1, monkeypatch, capsys):
    board_id = old_board()
    seed_orphans(2)
    connect = storage._connection
    statements = []

    def trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(storage, "_connection", trace)
    with closing(connect()) as observer:
        for count in (2, 0):
            statements.clear()
            token = observer.execute("PRAGMA data_version").fetchone()[0]
            with TestClient(app) as client:
                assert capsys.readouterr() == ("", "")
                log = (Path(os.environ["NM_LOG_DIR"]) / "board.log").read_text()
                assert json.loads(log.splitlines()[-1])["message"] == (
                    f"board startup ready: orphan_cleanup={count} schema=v4 integrity=ok foreign_keys=ok"
                )
                assert observer.execute("PRAGMA foreign_key_check").fetchall() == []
                assert (
                    observer.execute("SELECT id FROM boards").fetchone()[0] == board_id
                )
                assert (
                    observer.execute(
                        "SELECT count(*) FROM board_operations"
                    ).fetchone()[0]
                    == 1
                )
                if not count:
                    assert (
                        observer.execute("PRAGMA data_version").fetchone()[0] == token
                    )
                    assert "PRAGMA integrity_check" in statements
                    assert "PRAGMA foreign_key_check" in statements
                    assert "BEGIN IMMEDIATE" not in statements
                assert client.get("/board/healthz").status_code == 200
            assert capsys.readouterr() == ("", "")


def test_board_connections_enforce_foreign_keys(v1):
    board = old_board()
    with storage._transaction(write=True) as db:
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        for op in (
            (
                "INSERT INTO board_changes (board_id,version,kind,turn_state,actor_kind,actor_name,occurred_at) "
                "VALUES (?,1,'board_created','human','human','synthetic','2026-01-01T00:00:00Z')"
            ),
            (
                "INSERT INTO board_events (board_id,version,kind,actor_kind,actor_name,occurred_at) "
                "VALUES (?,2,'human_saved','human','synthetic','2026-01-01T00:00:00Z')"
            ),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                db.execute(op, (ABSENT_BOARD,))
            db.execute(op, (board,))
    migration.migrate()
    path = Path(os.environ["NM_DATA_DIR"]) / "board/board.db"
    for database in (None, path):
        with closing(storage._connection(database)) as db, db:
            assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            for op in (
                (
                    "INSERT INTO board_elements (board_id,element_id,revision,element_json,actor_kind,actor_name,updated_at) "
                    "VALUES (?,'new',1,'{}','human','synthetic','2026-01-01T00:00:00Z')"
                ),
                (
                    "INSERT INTO board_operations (board_id,id,board_revision,actor_kind,actor_name,summary,forward_json,revisions_json,closure_json,occurred_at) "
                    "VALUES (?,lower(hex(randomblob(16))),1,'human','synthetic','','{}','{}','{}','2026-01-01T00:00:00Z')"
                ),
            ):
                with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                    db.execute(op, (ABSENT_BOARD,))
                db.execute(op, (board,))
            db.execute("DELETE FROM board_elements WHERE element_id='new'")


def test_empty_database_startup_installs_verified_v4(capsys):
    with TestClient(app) as client:
        with closing(storage._connection()) as db:
            assert migration._schema(db) == migration._known().v4
        assert capsys.readouterr() == ("", "")
        log = (Path(os.environ["NM_LOG_DIR"]) / "board.log").read_text()
        assert json.loads(log.splitlines()[-1])["message"] == (
            "board startup ready: orphan_cleanup=0 schema=v4 integrity=ok foreign_keys=ok"
        )
        assert client.get("/board/healthz").status_code == 200


def v2_board():
    """A v2 database (the #244 release before trash) holding one board."""
    with storage._transaction(write=True) as db:
        migration._run(db, storage.ELEMENT_SCHEMA)
        assert migration._schema(db) == migration._known().v2
        board_id, now = uuid4().hex, storage._now()
        storage._insert(
            db,
            "boards",
            {
                "id": board_id,
                "title": "kept",
                "revision": 0,
                "created_at": now,
                "updated_at": now,
                "created_by": HUMAN.name,
                "updated_by": HUMAN.name,
            },
        )
    return board_id


def v3_boards():
    """An exact v3 database (ELEMENT_SCHEMA + TRASH_SCHEMA) with active and trashed rows."""
    active_id, trashed_id = uuid4().hex, uuid4().hex
    now = storage._now()
    op_id = uuid4().hex
    shape = rectangle("shape-1")
    with storage._transaction(write=True) as db:
        migration._run(db, storage.ELEMENT_SCHEMA)
        migration._run(db, storage.TRASH_SCHEMA)
        assert migration._schema(db) == migration._known().v3
        storage._insert(
            db,
            "boards",
            {
                "id": active_id,
                "title": "active v3 café",
                "revision": 1,
                "created_at": now,
                "updated_at": now,
                "created_by": HUMAN.name,
                "created_login": HUMAN.login,
                "updated_by": HUMAN.name,
                "updated_login": HUMAN.login,
                "deleted_at": None,
            },
        )
        storage._insert(
            db,
            "board_elements",
            {
                "board_id": active_id,
                "element_id": shape["id"],
                "revision": 1,
                "element_json": storage._json(shape),
                "tombstone_json": None,
                "cluster_id": None,
                "actor_kind": HUMAN.kind,
                "actor_name": HUMAN.name,
                "actor_login": HUMAN.login,
                "updated_at": now,
            },
        )
        storage._insert(
            db,
            "board_operations",
            {
                "id": op_id,
                "board_id": active_id,
                "board_revision": 1,
                "actor_kind": HUMAN.kind,
                "actor_name": HUMAN.name,
                "actor_login": HUMAN.login,
                "summary": "seed v3 shape",
                "forward_json": storage._json(
                    storage.operation_fact({shape["id"]: shape}, [])
                ),
                "inverse_json": storage._json(
                    storage.operation_fact({shape["id"]: None}, [])
                ),
                "revisions_json": storage._json({shape["id"]: 1}),
                "closure_json": storage._json({shape["id"]: 1}),
                "occurred_at": now,
            },
        )
        storage._insert(
            db,
            "boards",
            {
                "id": trashed_id,
                "title": "trashed v3",
                "revision": 0,
                "created_at": now,
                "updated_at": now,
                "created_by": HUMAN.name,
                "created_login": HUMAN.login,
                "updated_by": HUMAN.name,
                "updated_login": HUMAN.login,
                "deleted_at": now,
            },
        )
    return active_id, trashed_id


def test_startup_steps_v2_to_exact_v4_once(capsys):
    board = v2_board()
    with closing(storage._connection()) as observer:
        with TestClient(app) as client:
            log = (Path(os.environ["NM_LOG_DIR"]) / "board.log").read_text()
            assert json.loads(log.splitlines()[-1])["message"] == (
                "board startup ready: orphan_cleanup=0 schema=v4 integrity=ok foreign_keys=ok"
            )
            read = client.get(f"/board/api/boards/{board}/read").json()
            assert (read["id"], read["title"], read["revision"]) == (board, "kept", 0)
        assert migration._schema(observer) == migration._known().v4
        token = observer.execute("PRAGMA data_version").fetchone()[0]
        with TestClient(app):
            pass
        assert observer.execute("PRAGMA data_version").fetchone()[0] == token
    assert capsys.readouterr() == ("", "")


def test_exact_v3_to_v4_adds_only_activity_events_and_preserves_all_rows(capsys):
    active_id, trashed_id = v3_boards()
    with closing(storage._connection()) as observer:
        before_schema = migration._schema(observer)
        assert before_schema == migration._known().v3
        before_rows = contents(storage.ELEMENT_TABLES)
        with TestClient(app) as client:
            log = (Path(os.environ["NM_LOG_DIR"]) / "board.log").read_text()
            assert json.loads(log.splitlines()[-1])["message"] == (
                "board startup ready: orphan_cleanup=0 schema=v4 integrity=ok foreign_keys=ok"
            )
            assert client.get(f"/board/api/boards/{active_id}/read").status_code == 200
            assert client.get(f"/board/api/boards/{trashed_id}/read").status_code == 410
            assert client.get("/board/api/events").json() == {
                "events": [],
                "next_after": 0,
                "has_more": False,
            }
        after_schema = migration._schema(observer)
        assert after_schema == migration._known().v4
        assert before_schema < after_schema
        added = after_schema - before_schema
        assert len(added) == 1
        [(kind, name, table, _sql)] = list(added)
        assert (kind, name, table) == ("table", "activity_events", "activity_events")
        assert contents(storage.ELEMENT_TABLES) == before_rows
        assert contents(["activity_events"])["activity_events"] == []
        # Reopening v4 is a true no-op with PRAGMA data_version unchanged.
        token = observer.execute("PRAGMA data_version").fetchone()[0]
        with TestClient(app):
            pass
        assert observer.execute("PRAGMA data_version").fetchone()[0] == token
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("failure", ("exception", "schema_mismatch"))
def test_v3_to_v4_failure_rolls_back_and_leaves_exact_v3(monkeypatch, capsys, failure):
    v3_boards()
    with closing(storage._connection()) as observer:
        before_schema = migration._schema(observer)
        assert before_schema == migration._known().v3
        before_rows = contents(storage.ELEMENT_TABLES)

    original = migration._install_v4

    if failure == "exception":

        def fail_v4(db, v4):
            migration._run(db, storage.ACTIVITY_SCHEMA)
            raise sqlite3.OperationalError("forced v4 failure after table creation")

        monkeypatch.setattr(migration, "_install_v4", fail_v4)
        expected_error = (RuntimeError, "board migration failed")
    else:

        def corrupt_v4(db, v4):
            db.execute("CREATE INDEX extra_activity_idx ON boards(title)")
            original(db, v4)

        monkeypatch.setattr(migration, "_install_v4", corrupt_v4)
        expected_error = (BoardError, "^installed schema did not match v4$")

    with (
        pytest.raises(expected_error[0], match=expected_error[1]),
        TestClient(app),
    ):
        pytest.fail("lifespan yielded after failed v4 installation")

    with closing(storage._connection()) as observer:
        assert migration._schema(observer) == before_schema == migration._known().v3
        assert contents(storage.ELEMENT_TABLES) == before_rows
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "shape",
    (
        "v3_extra_table",
        "v4_extra_table",
        "malformed_outbox_columns",
        "malformed_outbox_index",
        "mixed_v2_with_activity",
    ),
)
def test_v3_v4_malformed_and_extra_schemas_fail_closed_without_writes(shape, capsys):
    if shape == "mixed_v2_with_activity":
        v2_board()
        with storage._transaction(write=True) as db:
            migration._run(db, storage.ACTIVITY_SCHEMA)
    else:
        v3_boards()
        if shape in ("v4_extra_table", "malformed_outbox_index"):
            migration.migrate()
        with storage._transaction(write=True) as db:
            if shape in ("v3_extra_table", "v4_extra_table"):
                db.execute("CREATE TABLE mystery (id TEXT)")
            elif shape == "malformed_outbox_columns":
                db.execute("CREATE TABLE activity_events (id INTEGER PRIMARY KEY)")
            elif shape == "malformed_outbox_index":
                db.execute(
                    "CREATE INDEX activity_events_object ON activity_events(object_id)"
                )

    with closing(storage._connection()) as observer:
        before_schema = migration._schema(observer)
        before_rows = contents(storage.ELEMENT_TABLES)
        token = observer.execute("PRAGMA data_version").fetchone()[0]
        with (
            pytest.raises(BoardError, match="^unrecognized board database schema$"),
            TestClient(app),
        ):
            pytest.fail("lifespan yielded with unrecognized schema")
        assert observer.execute("PRAGMA data_version").fetchone()[0] == token
        assert migration._schema(observer) == before_schema
        assert contents(storage.ELEMENT_TABLES) == before_rows
    assert capsys.readouterr() == ("", "")


def test_pre_nm235_schema_recognition_rejects_exact_v4_rollback_floor():
    """Executable rollback-floor proof: pre-NM-235 code recognizes only empty/v1/staging/v2/v3."""
    v3_boards()
    migration.migrate()
    known = migration._known()
    with closing(storage._connection()) as db:
        live_schema = migration._schema(db)
    assert live_schema == known.v4
    pre_nm235_known = (set(), known.v1, known.staging, known.v2, known.v3)
    assert live_schema not in pre_nm235_known
    assert live_schema != known.v3


def test_v4_tolerates_only_nm_core_run_tables(capsys):
    board = v2_board()
    migration.migrate()
    # The real scheduler receipts nm_core creates in every service database.
    Runs(load_manifest(SERVICE / "service.toml")).reconcile_interrupted()
    with closing(storage._connection()) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}
    assert set(runs.SCHEMA_OBJECTS) <= names
    with TestClient(app) as client:
        assert client.get(f"/board/api/boards/{board}/read").status_code == 200
    with storage._transaction(write=True) as db:
        db.execute("CREATE TABLE mystery (id TEXT)")
    with (
        pytest.raises(BoardError, match="^unrecognized board database schema$"),
        TestClient(app),
    ):
        pytest.fail("lifespan yielded with an unknown table")
    assert capsys.readouterr() == ("", "")
