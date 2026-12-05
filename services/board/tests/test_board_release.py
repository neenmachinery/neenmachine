import gzip
import json
import os
import runpy
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core import backup
from nm_svc_board import layout, migration, storage
from nm_svc_board.app import app
from test_board import API, create, freedraw, rectangle, text
from test_board_migration import old_board, v1  # noqa: F401
from test_collaboration import add, bound, delete, update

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
    assert (
        writer.execute("SELECT title FROM boards WHERE id=?", (ids[0],)).fetchone()[0]
        == "testing"
    )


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
    compose = migration.materialize_cluster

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

    monkeypatch.setattr(migration, "materialize_cluster", lossy_compose)
    with pytest.raises(driver["CheckFailed"], match=f"^{check_name}$"):
        driver["rehearse"](path, scratch)
    assert list(writer.iterdump()) == before
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("fault", ["namespace", "hash", "probe_order"])
def test_rehearsal_rejects_allocator_contract_mutation(tmp_path, monkeypatch, fault):
    fixture = Path(__file__).with_name("fixtures") / "v1-cutover.db.gz"
    source = tmp_path / "data/board/board.db"
    source.parent.mkdir(parents=True)
    source.write_bytes(gzip.decompress(fixture.read_bytes()))
    source.chmod(0o600)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    driver = runpy.run_path(str(DRIVER))
    allocate = layout.allocate_ids
    if fault == "namespace":

        def wrong_namespace(board, namespace, *args, **kwargs):
            return allocate(board, namespace + "-wrong", *args, **kwargs)

        monkeypatch.setattr(layout, "allocate_ids", wrong_namespace)
    elif fault == "hash":
        monkeypatch.setattr(layout, "sha256", lambda raw: sha256(raw + b"wrong"))
    else:
        probe = layout._allocate

        def wrong_probe_order(keys, occupied, candidate):
            return probe(
                keys,
                occupied,
                lambda key, i: candidate(key, (1, 0, 3, 2)[i] if i < 4 else i),
            )

        monkeypatch.setattr(layout, "_allocate", wrong_probe_order)
    with pytest.raises(driver["CheckFailed"], match="^semantic_elements$"):
        driver["rehearse"](source, scratch)
    assert not list(scratch.iterdir())


@pytest.mark.parametrize(
    "wrong_facts",
    [
        "{}",
        '{"stages":"Changed"}',
        '{"extra":"Extra","stages":"PRIVATE_GROUP café λ"}',
        '{"stages": "PRIVATE_GROUP café λ"}',
    ],
    ids=["missing", "changed", "extra", "noncanonical"],
)
def test_rehearsal_rejects_wrong_board_facts(
    source, tmp_path, monkeypatch, wrong_facts
):
    path, writer, (board, _) = source
    before = list(writer.iterdump())
    driver = runpy.run_path(str(DRIVER))
    stage = migration._stage

    def lossy_stage(db, boards, events, turns, scenes):
        # Simulate a self-consistent converter defect; staging alone cannot catch it.
        elements, human_count, _ = scenes[board]
        scenes[board] = elements, human_count, wrong_facts
        stage(db, boards, events, turns, scenes)

    monkeypatch.setattr(migration, "_stage", lossy_stage)
    with pytest.raises(driver["CheckFailed"], match="^legacy_group_facts$"):
        driver["rehearse"](path, tmp_path)
    assert list(writer.iterdump()) == before
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("native", [False, True], ids=["migrated", "native"])
def test_public_edits_never_write_or_expose_group_archive(source, native):
    _, _, (board, _) = source
    column = "legacy_group_facts_json"
    expected = "{}" if native else '{"stages":"PRIVATE_GROUP café λ"}'
    forged = {column: {"stages": "FORGED"}}

    def scene(client):
        response = client.get(path + "/scene")
        assert response.status_code == 200, response.text
        for wire in (response.text, client.get(path + "/read").text):
            assert all(
                value not in wire for value in (column, "PRIVATE_GROUP", "FORGED")
            )
        with storage._transaction() as db:
            assert (
                db.execute(
                    "SELECT legacy_group_facts_json FROM boards WHERE id=?", (board,)
                ).fetchone()[0]
                == expected
            )
        return response.json()

    def submit(client, *ops, status=200, **extra):
        before = scene(client)
        response = client.post(
            path + "/apply", json={"operations": ops, "summary": "edit", **extra}
        )
        assert response.status_code == status, response.text
        if status != 200:
            assert scene(client) == before
        return response.json()

    with TestClient(app) as client:
        if native:
            board = create(client)["id"]
        path = f"{API}/{board}"
        member = rectangle("fresh", groupIds=["new_group"])
        submit(client, add(dict(member, customData={"board": forged})))
        assert any(row["element"] == member for row in scene(client)["elements"])
        row = next(
            row for row in scene(client)["elements"] if row["element"]["groupIds"]
        )
        element, revision = row["element"], row["revision"]
        ident = element["id"]
        stripped = {k: v for k, v in element.items() if k != "customData"}
        replacement = dict(stripped, opacity=80)
        edit = update(replacement, revision)
        for ops, status, extra in (
            ((edit,), 422, forged),
            ((edit, edit), 422, {}),
            ((update(replacement, revision + 1),), 409, {}),
            ((update(dict(replacement, width="invalid"), revision),), 422, {}),
        ):
            submit(client, *ops, status=status, **extra)
        revision = submit(client, edit)["element_revisions"][ident]
        browser = dict(
            replacement,
            opacity=90,
            version=2,
            versionNonce=42,
            customData={"board": forged},
        )
        revision = submit(client, update(browser, revision))["element_revisions"][ident]
        row = next(
            row for row in scene(client)["elements"] if row["element"]["id"] == ident
        )
        assert row["element"] == dict(replacement, opacity=90)
        gone = submit(client, delete(ident, revision))
        restore = dict(
            update(dict(browser, boundElements=None), gone["element_revisions"][ident]),
            op="restore",
        )
        restored = submit(client, restore)
        assert any(row["element"]["id"] == ident for row in scene(client)["elements"])
        response = client.post(
            f"{path}/operations/{restored['operation_id']}/undo", json={}
        )
        assert response.status_code == 200, response.text
        assert all(row["element"]["id"] != ident for row in scene(client)["elements"])

    with TestClient(app) as client:
        while members := [
            row for row in scene(client)["elements"] if row["element"]["groupIds"]
        ]:
            row = members[0]
            submit(client, delete(row["element"]["id"], row["revision"]))
        assert not any(row["element"]["groupIds"] for row in scene(client)["elements"])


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


def test_release_preserves_large_overlapping_group_facts(v1, tmp_path):  # noqa: F811
    members = [f"node{i}" for i in range(21)]
    facts = {f"group{i:02}": "🧪" * 500 for i in range(50)}
    document = {
        "format": "board/v1",
        "items": [
            {
                "kind": "node",
                "id": member,
                "label": member,
                "shape": "box",
                "parent": "root",
            }
            for member in members
        ]
        + [
            {"kind": "group", "id": ident, "label": label, "members": members}
            for ident, label in reversed(list(facts.items()))
        ],
    }
    board = old_board("testing", semantic=True)
    with storage._transaction(write=True) as db:
        db.execute(
            "UPDATE boards SET structure_json=? WHERE id=?",
            (storage._json(document), board),
        )
    path = Path(os.environ["NM_DATA_DIR"]) / "board/board.db"
    driver = runpy.run_path(str(DRIVER))
    try:
        report = driver["rehearse"](path, tmp_path)
    except driver["CheckFailed"] as exc:
        pytest.fail(f"valid v1 overlapping groups must migrate and render: {exc}")
    assert report["rendered_board_count"] == 1 and report["idempotent"]
    migration.migrate()
    captured = driver["capture_v2"](path)
    snapshot = tmp_path / "v2.db"
    snapshot.touch(mode=0o600)
    backup._snapshot(path, snapshot)
    assert driver["capture_v2"](snapshot) == captured
    boards, elements, _ = captured
    assert boards[0]["legacy_group_facts_json"] == json.dumps(
        facts, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    assert all("🧪" not in row["element_json"] for row in elements)


def test_exact_v1_persisted_domain_rehearses(tmp_path, monkeypatch):
    fixture = Path(__file__).with_name("fixtures") / "v1-cutover.db.gz"
    source = tmp_path / "data/board/board.db"
    source.parent.mkdir(parents=True)
    source.write_bytes(gzip.decompress(fixture.read_bytes()))
    source.chmod(0o600)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    driver = runpy.run_path(str(DRIVER))
    with closing(sqlite3.connect(source)) as db:
        ident, saved = db.execute(
            "SELECT id,human_scene_json FROM boards WHERE title='id collision combined'"
        ).fetchone()

    def staged_ids(db):
        return {
            (part["semanticId"], part["part"]): (
                e["id"],
                e["groupIds"],
                part["layoutGroupId"],
            )
            for (raw,) in db.execute(
                "SELECT element_json FROM v2_stage_board_elements WHERE board_id=? AND actor_kind='agent'",
                (ident,),
            )
            for e in [json.loads(raw)]
            for part in [e["customData"]["board"]]
        }

    install = migration._install
    baseline = []

    def capture_install(db):
        baseline.append(staged_ids(db))
        install(db)

    monkeypatch.setattr(migration, "_install", capture_install)
    try:
        report = driver["rehearse"](source, scratch)
    except driver["CheckFailed"] as exc:
        pytest.fail(f"boards written by exact v1 storage must pass cutover: {exc}")
    assert report["rendered_board_count"] == 20
    assert report["human_element_count"] == 1960
    assert report["pressure_value_count"] == 2
    assert report["point_pair_count"] > 100_000
    assert report["idempotent"]

    prefix = f"{ident}\0m_{ident}\0"
    # Two probes are occupied in each domain. The title's probe zero is
    # occupied only as a human group ID, so the generated title keeps it.
    for key, domain, local in (
        (("left", "node"), "e", "left:node\x002"),
        (("left", "node"), "g", f"m_{ident}:pair\x002"),
        (("area", "title"), "e", "area:title\x000"),
    ):
        expected = f"{domain}_" + sha256(f"{prefix}{local}".encode()).hexdigest()[:40]
        element_id, memberships, _ = baseline[0][key]
        assert (element_id if domain == "e" else memberships[0]) == expected

    # Change only the order of the exact persisted collision input on a test copy.
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "UPDATE boards SET human_scene_json=? WHERE id=?",
            (json.dumps(list(reversed(json.loads(saved)))), ident),
        )

    # A failed install leaves staging behind. The next migrate opens the DB afresh.
    migrate = migration.migrate
    attempts = []

    def interrupted(db):
        attempts.append(staged_ids(db))
        if len(attempts) == 1:
            raise sqlite3.OperationalError("forced install interruption")
        install(db)

    def retry():
        if not attempts:
            with pytest.raises(
                sqlite3.OperationalError, match="forced install interruption"
            ):
                migrate()
        migrate()

    monkeypatch.setattr(migration, "_install", interrupted)
    monkeypatch.setattr(migration, "migrate", retry)
    repeated = driver["rehearse"](source, scratch)
    assert repeated["idempotent"]
    assert len(attempts) == 2 and len(attempts[0]) == 9
    assert baseline[0] == attempts[0] == attempts[1]
