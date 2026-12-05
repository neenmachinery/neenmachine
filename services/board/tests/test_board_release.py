import json
import os
import runpy
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from nm_svc_board import migration, storage
from test_board import freedraw, rectangle, text
from test_board_migration import old_board, v1  # noqa: F401
from test_collaboration import bound

DRIVER = Path(__file__).resolve().parents[1] / "check/release.py"


@pytest.fixture
def source(v1):  # noqa: F811
    path = Path(os.environ["NM_DATA_DIR"]) / "board/board.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        ident = old_board("testing", semantic=True, turn="active")
        private = old_board(
            "PRIVATE_TITLE",
            [
                rectangle(
                    "PRIVATE_CARD",
                    width=160,
                    height=80,
                    boundElements=[bound("PRIVATE_LABEL", "text")],
                ),
                text("PRIVATE_LABEL", value="PRIVATE_TEXT", containerId="PRIVATE_CARD"),
                freedraw(
                    "PRIVATE_STROKE", pressures=[0.3, 0.8], simulatePressure=False
                ),
            ],
            turn="waiting",
        )
        old_board(turn="finished")
        writer.execute(
            "UPDATE board_events SET actor_login='PRIVATE_LOGIN', actor_name='PRIVATE_ACTOR'"
        )
        writer.commit()
        with closing(
            sqlite3.connect(path.absolute().as_uri() + "?immutable=1", uri=True)
        ) as bare:
            assert bare.execute("SELECT count(*) FROM boards").fetchone() == (0,)
        yield path, writer, (ident, private)


def test_online_rehearsal_reconciles_wal_without_disclosing_contents(source, tmp_path):
    path, writer, ids = source
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    driver = runpy.run_path(str(DRIVER)) if DRIVER.is_file() else {}
    report = driver["rehearse"](path, scratch) if driver else {}
    assert report.get("board_count") == 3, (
        "release rehearsal must count committed WAL-only boards"
    )
    assert report == {
        "report_version": 1,
        "schema_version": 2,
        "table_count": 3,
        "board_count": 3,
        "human_element_count": 3,
        "semantic_element_count": 2,
        "relationship_edge_count": 4,
        "operation_count": 13,
        "event_count": 11,
        "open_turn_count": 2,
        "point_pair_count": 2,
        "pressure_value_count": 2,
        "rendered_board_count": 3,
        "render_warning_count": 0,
        "board_list_urls_match": True,
        "history_matches": True,
        "candidate_gate_passed": True,
        "idempotent": True,
        "snapshot_sha256": report["snapshot_sha256"],
    }
    wire = driver["serialize"](report)
    assert json.loads(wire) == report
    for value in (
        *ids,
        "testing",
        "PRIVATE_",
        str(path),
        "/board/",
        "actor_login",
        "element_json",
    ):
        assert value not in wire
    assert list(scratch.iterdir()) == []
    assert writer.execute("SELECT count(*) FROM boards").fetchone() == (3,)
    assert migration._schema(writer) == migration._known()[0]
    assert storage._board(writer, ids[0])[1] == "testing"


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("UPDATE boards SET title='secret-corruption'", "board_list_urls"),
        (
            "UPDATE board_elements SET element_json=json_set(element_json,'$.pressures',json('[0.4,0.8]')) WHERE element_id='PRIVATE_STROKE'",
            "complete_elements",
        ),
        (
            "UPDATE board_elements SET element_json=json_set(element_json,'$.boundElements',NULL) WHERE element_id='PRIVATE_CARD'",
            "canonical_elements",
        ),
        ("UPDATE board_operations SET summary='secret-corruption'", "history_mapping"),
        ("CREATE TABLE board_turns(id)", "v2_schema"),
        ("CREATE TABLE v2_stage_boards(id)", "v2_schema"),
        ("CREATE TABLE fourth_table(id)", "v2_schema"),
    ],
)
def test_rejects_cutover_drift(source, tmp_path, monkeypatch, sql, expected):
    driver = runpy.run_path(str(DRIVER))
    original = migration.migrate

    def corrupt():
        original()
        with storage._transaction(write=True) as db:
            db.execute(sql)

    monkeypatch.setattr(migration, "migrate", corrupt)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    with pytest.raises(driver["CheckFailed"], match=f"^{expected}$"):
        driver["rehearse"](source[0], scratch)
    assert not list(scratch.iterdir())
    assert migration._schema(source[1]) == migration._known()[0]


def test_rejects_second_migration_drift(source, tmp_path, monkeypatch):
    driver = runpy.run_path(str(DRIVER))
    original = migration.migrate

    def corrupt_on_rerun():
        with closing(storage._connection()) as db:
            if migration._schema(db) == migration._known()[2]:
                with db:
                    db.execute("DELETE FROM board_operations WHERE cursor = 1")
        original()

    monkeypatch.setattr(migration, "migrate", corrupt_on_rerun)
    with pytest.raises(driver["CheckFailed"], match="^idempotence$"):
        driver["rehearse"](source[0], tmp_path)
    assert not list(tmp_path.iterdir())


def test_refuses_unsafe_paths_and_imports_before_acquisition(
    source, tmp_path, monkeypatch
):
    driver = runpy.run_path(str(DRIVER))
    path, _, _ = source
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(scratch)
    inside = path.parent / "scratch"
    inside.mkdir(mode=0o700)
    (scratch / "nonempty").touch()

    def unexpected(*_):
        pytest.fail("unsafe rehearsal attempted acquisition")

    monkeypatch.setattr(driver["backup"], "_snapshot", unexpected)
    for dest in (path, link, inside, scratch):
        with pytest.raises(driver["CheckFailed"], match="^private_paths$"):
            driver["rehearse"](path, dest)
    monkeypatch.setattr(migration, "__file__", str(tmp_path / "wrong.py"))
    with pytest.raises(driver["CheckFailed"], match="^candidate_imports$"):
        driver["rehearse"](path, scratch)


@pytest.mark.parametrize(
    "failure", ["v1_schema", "migration", "production_render", "candidate_metrics"]
)
def test_redacts_errors_and_cleans_private_copy(source, tmp_path, monkeypatch, failure):
    driver = runpy.run_path(str(DRIVER))
    path, writer, _ = source
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    render_calls = []

    def private_error(*_, **__):
        raise ValueError("PRIVATE_CONTENT")

    if failure == "v1_schema":
        writer.execute("CREATE TABLE unknown(id)")
        writer.commit()
    elif failure == "migration":
        monkeypatch.setattr(migration, "migrate", private_error)
    elif failure == "production_render":
        monkeypatch.setattr(driver["render"], "render_png", private_error)
    else:
        render = driver["render"].render_png

        def record(elements, **kwargs):
            render_calls.append(elements)
            return render(elements, **kwargs)

        monkeypatch.setattr(driver["render"], "render_png", record)
        monkeypatch.setattr(driver["layout"], "compose_cluster", private_error)
    before = list(writer.iterdump())
    with pytest.raises(driver["CheckFailed"], match=f"^{failure}$"):
        driver["rehearse"](path, scratch)
    if failure == "candidate_metrics":
        assert render_calls and any(e.get("customData") for e in render_calls[-1])
    assert list(writer.iterdump()) == before
    assert not list(scratch.iterdir())
