import json
import os
import runpy
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_svc_board import migration, storage
from nm_svc_board.app import app
from nm_svc_board.model import BoardError
from test_board import freedraw, rectangle, text
from test_board_migration import old_board, v1  # noqa: F401
from test_collaboration import add, apply, bound, delete, snapshot, update

DRIVER = Path(__file__).resolve().parents[1] / "check/release.py"


ALL_KINDS = {
    "format": "board/v1",
    "items": [
        {
            "kind": "container",
            "id": "system",
            "label": "System",
            "direction": "right",
            "parent": "root",
        },
        {
            "kind": "node",
            "id": "start",
            "label": "Input\nWide label\nMore data",
            "shape": "ellipse",
            "parent": "system",
        },
        {
            "kind": "node",
            "id": "end",
            "label": "Output\nWide label\nMore data",
            "shape": "box",
            "parent": "system",
        },
        {
            "kind": "group",
            "id": "stages",
            "label": "PRIVATE_GROUP café λ",
            "members": ["start", "end"],
        },
        {
            "kind": "connection",
            "id": "relay",
            "from": "start",
            "to": "end",
            "label": "sync",
        },
        {"kind": "text", "id": "caption", "text": "Report café λ", "parent": "system"},
    ],
}


@pytest.fixture
def source(v1):  # noqa: F811
    path = Path(os.environ["NM_DATA_DIR"]) / "board/board.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        ident = old_board("testing", semantic=True, turn="active")
        writer.execute(
            "UPDATE boards SET structure_json=? WHERE id=?",
            (json.dumps(ALL_KINDS), ident),
        )
        writer.commit()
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
    driver = runpy.run_path(str(DRIVER))
    report = driver["rehearse"](path, scratch)
    assert report.get("board_count") == 3, (
        "release rehearsal must count committed WAL-only boards"
    )
    assert report == {
        "report_version": 1,
        "schema_version": 2,
        "table_count": 3,
        "board_count": 3,
        "human_element_count": 3,
        "semantic_element_count": 9,
        "relationship_edge_count": 18,
        "operation_count": 13,
        "event_count": 11,
        "open_turn_count": 2,
        "point_pair_count": 4,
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


def _mutate_composed_parts(result, loss):
    parts = {element["id"]: element for element in result["elements"]}
    match loss:
        case "visible_text_changed":
            parts["caption:text"]["text"] = "Different caption"
        case "shape_changed":
            parts["start:node"]["type"] = "rectangle"
        case "parent_missing":
            parts["caption:text"]["frameId"] = None
        case "child_text_missing":
            label = parts.pop("start:node-label")
            result["elements"] = list(parts.values())
            owner = parts["start:node"]
            owner["boundElements"].remove({"id": label["id"], "type": "text"})


@pytest.mark.parametrize(
    ("loss", "check_name"),
    [
        ("label_missing", "semantic_elements"),
        ("label_changed", "semantic_elements"),
        ("endpoints_swapped", "semantic_relationships"),
        ("group_missing", "semantic_relationships"),
        ("parent_missing", "semantic_relationships"),
        ("shape_changed", "semantic_elements"),
        ("child_text_missing", "semantic_elements"),
        ("group_label_missing", "semantic_elements"),
        ("group_label_changed", "semantic_elements"),
        ("group_label_extra", "semantic_elements"),
        ("visible_text_changed", "semantic_elements"),
    ],
)
def test_rehearsal_rejects_deterministic_semantic_loss(
    source, tmp_path, monkeypatch, loss, check_name
):
    driver = runpy.run_path(str(DRIVER))
    path, writer, _ = source
    before = list(writer.iterdump())
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    compose = migration.compose_cluster
    convert = migration._convert

    def lossy_convert(board):
        elements, human_count = convert(board)
        for e in elements[human_count:]:
            meta = e["customData"]["board"]
            match (loss, *_part(e)):
                case ("group_label_missing", "end", "node"):
                    meta.pop("legacyGroups")
                case ("group_label_changed", "end", "node"):
                    meta["legacyGroups"]["stages"] = "Different label"
                case ("group_label_extra", "end", "node-label"):
                    meta["legacyGroups"] = {"stages": "PRIVATE_GROUP café λ"}
        return elements, human_count

    def lossy_compose(request, context):
        # A deterministic converter defect, not a post-conversion inconsistency.
        items = [dict(item) for item in request["items"]]
        by_id = {item["id"]: item for item in items}
        edge = by_id["relay"]
        match loss:
            case "label_missing":
                edge.pop("label")
            case "label_changed":
                edge["label"] = "sink"
            case "endpoints_swapped":
                edge["from"], edge["to"] = edge["to"], edge["from"]
            case "group_missing":
                items.remove(by_id["stages"])
        result = compose(dict(request, items=items), context)
        _mutate_composed_parts(result, loss)
        return result

    monkeypatch.setattr(migration, "compose_cluster", lossy_compose)
    monkeypatch.setattr(migration, "_convert", lossy_convert)
    with pytest.raises(driver["CheckFailed"], match=f"^{check_name}$"):
        driver["rehearse"](path, scratch)
    assert list(writer.iterdump()) == before
    assert not list(scratch.iterdir())


@pytest.fixture
def migrated_groups(v1):  # noqa: F811
    ident = old_board("group fixture", semantic=True)
    items = [
        dict(item, members=["start", "end", "third"])
        if item["id"] == "stages"
        else item
        for item in ALL_KINDS["items"]
    ]
    items += [
        {
            "kind": "node",
            "id": "third",
            "label": "Extra",
            "shape": "box",
            "parent": "system",
        },
        {
            "kind": "group",
            "id": "notes",
            "label": "Side notes",
            "members": ["end", "third"],
        },
    ]
    with storage._transaction(write=True) as db:
        db.execute(
            "UPDATE boards SET structure_json=? WHERE id=?",
            (json.dumps({"format": "board/v1", "items": items}), ident),
        )
    migration.migrate()
    return ident


_GROUP_FACTS = {
    ("start", "node"): {"stages": "PRIVATE_GROUP café λ"},
    ("end", "node"): {"stages": "PRIVATE_GROUP café λ", "notes": "Side notes"},
    ("third", "node"): {"stages": "PRIVATE_GROUP café λ", "notes": "Side notes"},
}


def _part(element):
    meta = element["customData"]["board"]
    return meta["semanticId"], meta["part"]


def _group_facts(rows):
    return {
        _part(row["element"]): meta["legacyGroups"]
        for row in rows.values()
        if "legacyGroups"
        in (meta := row["element"].get("customData", {}).get("board", {}))
    }


@pytest.mark.parametrize(
    "member",
    [
        pytest.param(("start", "node"), id="first"),
        pytest.param(("end", "node"), id="middle"),
        pytest.param(("third", "node"), id="last"),
    ],
)
def test_migrated_group_metadata_survives_member_delete(migrated_groups, member):
    board = migrated_groups
    before = snapshot(board)
    removed = next(
        ident for ident, row in before.items() if _part(row["element"]) == member
    )
    apply(board, delete(removed, before[removed]["revision"]))
    after = snapshot(board)
    assert removed not in after
    for ident, row in after.items():
        assert row["element"]["groupIds"] == before[ident]["element"]["groupIds"]
    assert _group_facts(after) == {
        key: facts for key, facts in _GROUP_FACTS.items() if key != member
    }, "deleting a primary member must preserve exact legacy group facts on survivors"


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"opacity": 80}, id="update"),
        pytest.param({"x": 1}, id="move"),
        pytest.param({"groupIds": []}, id="ungroup"),
    ],
)
def test_migrated_group_metadata_survives_update(migrated_groups, changes):
    board = migrated_groups
    row = next(
        row
        for row in snapshot(board).values()
        if _part(row["element"]) == ("third", "node")
    )
    element = row["element"]
    if "x" in changes:
        changes = {"x": element["x"] + changes["x"]}
    apply(board, update(dict(element, **changes), row["revision"]))
    with TestClient(app):  # Run the normal startup on the edited v2 database.
        after = snapshot(board)
    assert {key: after[element["id"]]["element"][key] for key in changes} == changes
    assert _group_facts(after) == _GROUP_FACTS


@pytest.mark.parametrize(
    ("rejected", "status"), [("stale", 409), ("duplicate", 422), ("malformed", 422)]
)
def test_failed_group_edits_leave_committed_state_unchanged(
    migrated_groups, rejected, status
):
    board = migrated_groups
    before = snapshot(board)
    rows = {_part(row["element"]): row for row in before.values()}
    first, middle = rows["start", "node"], rows["end", "node"]
    valid = update(dict(first["element"], opacity=80), first["revision"])
    match rejected:
        case "stale":
            failure = delete(middle["element"]["id"], middle["revision"] + 1)
        case "duplicate":
            failure = valid
        case "malformed":
            bad = dict(
                middle["element"], customData={"board": {"legacyGroups": {"stages": 7}}}
            )
            failure = update(bad, middle["revision"])
    with pytest.raises(BoardError) as error:
        apply(board, valid, failure)
    assert error.value.status == status
    after = snapshot(board)
    assert after == before
    assert _group_facts(after) == _GROUP_FACTS


def test_migrated_group_metadata_ends_with_last_member(migrated_groups):
    board = migrated_groups
    before = snapshot(board)
    for members, survivor in [
        ({"start", "end"}, {("third", "node"): _GROUP_FACTS["third", "node"]}),
        ({"third"}, {}),
    ]:
        apply(
            board,
            *(
                delete(ident, row["revision"])
                for ident, row in before.items()
                if _part(row["element"])[0] in members
            ),
        )
        before = snapshot(board)
        assert _group_facts(before) == survivor
    fresh = [rectangle(ident, groupIds=["new_group"]) for ident in ("new-a", "new-b")]
    apply(board, *(add(e) for e in fresh))
    after = snapshot(board)
    assert [after[e["id"]]["element"]["groupIds"] for e in fresh] == [
        ["new_group"],
        ["new_group"],
    ]
    assert not _group_facts(after)


@pytest.mark.parametrize("error", [None, OSError, KeyboardInterrupt])
def test_report_publishes_atomically(tmp_path, monkeypatch, error):
    driver = runpy.run_path(str(DRIVER))
    final = tmp_path / "rehearsal.json"
    wire = '{"board_count": 3}\n'
    (tmp_path / ".env").touch()
    globals_ = driver["main"].__globals__
    monkeypatch.setattr(
        driver["sys"],
        "argv",
        [
            str(DRIVER),
            "rehearse",
            "--config-root",
            str(tmp_path),
            "--scratch",
            str(tmp_path),
            "--revision",
            "fixture",
        ],
    )
    monkeypatch.setitem(globals_, "prove_revision", lambda _: None)
    monkeypatch.setitem(globals_, "rehearse", lambda *_: {})
    monkeypatch.setitem(globals_, "serialize", lambda _: wire)
    replace = Path.replace
    staged = []

    def inspect_pending(path, target):
        assert path.parent == tmp_path and target == final and not final.exists()
        assert path.read_text() == wire and path.stat().st_mode & 0o777 == 0o600
        staged.append(path)
        if error:
            raise error("PRIVATE_REPORT_ERROR")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", inspect_pending)
    if error:
        expected = (
            KeyboardInterrupt if error is KeyboardInterrupt else driver["CheckFailed"]
        )
        with pytest.raises(expected):
            driver["main"]()
        assert not final.exists(), "failed publication must not leave a final report"
    else:
        driver["main"]()
        assert final.read_text() == wire
    assert len(staged) == 1 and not staged[0].exists(), (
        "publish via a private sibling, then clean it up"
    )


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
