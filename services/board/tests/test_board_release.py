import gzip
import json
import os
import runpy
import signal
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing, suppress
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
REVISION = "0123456789abcdef0123456789abcdef01234567"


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
def wal_writer():
    with ExitStack() as stack:

        def open_writer(path):
            db = stack.enter_context(closing(sqlite3.connect(path)))
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            # Make a WAL frame without changing any product row or schema.
            db.execute("PRAGMA user_version=1")
            return db

        yield open_writer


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


@pytest.mark.parametrize("command", ["locate", "audit-report"])
def test_release_cli_exposes_command(command):
    result = subprocess.run(
        [sys.executable, "-IB", str(DRIVER), command, "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, (
        f"committed CLI must expose {command}: {result.stderr}"
    )


def test_source_acquisition_is_os_read_only(source, tmp_path):
    path, writer, _ = source
    # Publish a read mark at the latest commit while setup still has write access.
    writer.execute("SELECT count(*) FROM boards").fetchone()
    files = [path, path.with_suffix(".db-wal"), path.with_suffix(".db-shm")]
    modes = {p: p.stat().st_mode & 0o777 for p in [*files, path.parent]}
    for p in files:
        p.chmod(0o400)
    path.parent.chmod(0o500)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)

    def capture():
        # Reads can change atime; fcntl lock state is not file content.
        return [
            (
                p.read_bytes(),
                p.stat().st_mtime_ns,
                p.stat().st_ctime_ns,
                p.stat().st_mode,
                p.stat().st_ino,
                p.stat().st_size,
            )
            for p in files
        ]

    try:
        assert not any(os.access(p, os.W_OK) for p in modes)
        before = capture()
        result = subprocess.run(
            [
                sys.executable,
                "-IB",
                "-c",
                """
import os, runpy, sqlite3, sys
from pathlib import Path

driver, source, dest = map(Path, sys.argv[1:])
connect = sqlite3.connect
seen = []
class Source(sqlite3.Connection):
    def backup(self, target, **kwargs):
        query_only = self.execute('PRAGMA query_only').fetchone()[0]
        try:
            self.execute("ATTACH DATABASE ':memory:' AS forbidden")
        except sqlite3.DatabaseError as exc:
            denied = exc.sqlite_errorcode == sqlite3.SQLITE_AUTH
        else:
            self.execute('DETACH DATABASE forbidden')
            denied = False
        seen.append((query_only, denied))
        return super().backup(target, **kwargs)

def tracked(database, *args, **kwargs):
    if str(database).startswith(source.as_uri()):
        assert database == source.as_uri() + '?mode=ro&readonly_shm=1' and kwargs['uri'] is True
        kwargs['factory'] = Source
    return connect(database, *args, **kwargs)

sqlite3.connect = tracked
report = runpy.run_path(str(driver))['rehearse'](source, dest)
assert report['board_count'] == 3, 'backup must include WAL-only boards'
assert seen == [(1, True)], 'source backup must be query-only with a deny-write authorizer'
""",
                str(DRIVER),
                str(path),
                str(scratch),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert capture() == before
        assert set(path.parent.iterdir()) == set(files)
        assert not list(scratch.iterdir())
        assert result.returncode == 0, result.stderr
    finally:
        for p, mode in reversed(tuple(modes.items())):
            p.chmod(mode)


def test_online_rehearsal_reconciles_wal_without_disclosing_contents(source, tmp_path):
    path, writer, ids = source
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    driver = runpy.run_path(str(DRIVER))
    report = driver["rehearse"](path, scratch)
    assert report.get("board_count") == 3, (
        "release rehearsal must count committed WAL-only boards"
    )
    assert "snapshot_sha256" not in report, (
        "durable report must not retain a snapshot checksum"
    )
    assert report == {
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
        "source_wal_mode_verified": True,
        "candidate_thresholds": dict.fromkeys(driver["THRESHOLDS"], True),
    }
    report["revision"] = REVISION
    wire = driver["serialize"](report, REVISION)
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
def test_rehearsal_rejects_allocator_contract_mutation(
    tmp_path, monkeypatch, fault, wal_writer
):
    fixture = Path(__file__).with_name("fixtures") / "v1-cutover.db.gz"
    source = tmp_path / "data/board/board.db"
    source.parent.mkdir(parents=True)
    source.write_bytes(gzip.decompress(fixture.read_bytes()))
    source.chmod(0o600)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    driver = runpy.run_path(str(DRIVER))
    wal_writer(source)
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


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS sandbox-exec")
def test_macos_sandbox_preserves_wal_source():
    driver = runpy.run_path(str(DRIVER))
    driver["prove_imports"]()
    driver["prove_wal_vfs"]()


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
    monkeypatch.setitem(globals_, "prove_revision", lambda _: REVISION)
    monkeypatch.setenv("_NM_BOARD_RELEASE_SANDBOX", "1")
    monkeypatch.setitem(globals_, "_sandbox_verified", lambda _: True)
    (tmp_path / ".env").chmod(0o600)
    monkeypatch.setitem(globals_, "rehearse", lambda *_: {})
    monkeypatch.setitem(globals_, "serialize", lambda *_: wire)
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

    monkeypatch.setitem(driver["rehearse"].__globals__, "_online_backup", unexpected)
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


def test_release_preserves_large_overlapping_group_facts(v1, tmp_path, wal_writer):  # noqa: F811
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
    wal_writer(path)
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


def test_exact_v1_persisted_domain_rehearses(tmp_path, monkeypatch, wal_writer):
    fixture = Path(__file__).with_name("fixtures") / "v1-cutover.db.gz"
    source = tmp_path / "data/board/board.db"
    source.parent.mkdir(parents=True)
    source.write_bytes(gzip.decompress(fixture.read_bytes()))
    source.chmod(0o600)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    driver = runpy.run_path(str(DRIVER))
    writer = wal_writer(source)
    ident, saved = writer.execute(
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
    with writer:
        writer.execute(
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


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS release boundary")
def test_wal_capability_proves_stable_source_and_disappearing_sidecars():
    runpy.run_path(str(DRIVER))["prove_wal_vfs"]()


@pytest.mark.parametrize("unsafe", ["missing", "symlink", "directory", "journal"])
def test_unsafe_sidecar_stops_before_sqlite_or_destination(
    source, tmp_path, monkeypatch, unsafe
):
    driver = runpy.run_path(str(DRIVER))
    path, _, _ = source
    shm = path.with_suffix(".db-shm")
    with monkeypatch.context() as patch:
        if unsafe == "journal":
            path.with_suffix(".db-journal").touch()
        else:
            saved = shm.with_suffix(".saved")
            shm.rename(saved)
            if unsafe == "symlink":
                shm.symlink_to(saved)
            if unsafe == "directory":
                shm.mkdir()

        def unexpected(*_, **__):
            pytest.fail("unsafe sidecar reached SQLite, scratch creation or migration")

        patch.setattr(sqlite3, "connect", unexpected)
        patch.setattr(driver["tempfile"], "TemporaryDirectory", unexpected)
        patch.setattr(migration, "migrate", unexpected)
        try:
            with pytest.raises(driver["CheckFailed"], match="^source_files$"):
                driver["rehearse"](path, tmp_path)
        finally:
            if unsafe == "journal":
                path.with_suffix(".db-journal").unlink()
            else:
                if unsafe == "directory":
                    shm.rmdir()
                else:
                    shm.unlink(missing_ok=True)
                saved.rename(shm)


@pytest.fixture
def synthetic_evidence(tmp_path):
    driver = runpy.run_path(str(DRIVER))
    report = tmp_path / "rehearsal.json"
    report.touch(mode=0o600)
    report.write_text(
        driver["serialize"](
            {
                **dict.fromkeys(driver["COUNTS"], 1),
                **dict.fromkeys(driver["FLAGS"], True),
                "revision": REVISION,
                "candidate_thresholds": dict.fromkeys(driver["THRESHOLDS"], True),
            },
            REVISION,
        )
    )
    evidence = tmp_path / "browser"
    evidence.mkdir(mode=0o700)
    panels = list(reversed(list(driver["_evidence_panels"](REVISION))))
    template = driver["Template"](
        (driver["ROOT"] / "web/check/board-release-panel.html").read_text().rstrip()
    )
    manifest = evidence / "manifest.json"
    manifest.touch(mode=0o600)
    manifest.write_text(json.dumps({"revision": REVISION, "panels": panels}))
    for panel in panels:
        html = evidence / panel["panel"]
        html.touch(mode=0o600)
        html.write_text(driver["_panel_text"](template, REVISION, panel))
        for capture in panel["captures"]:
            (evidence / capture["file"]).touch(mode=0o600)
    return driver, report, evidence


def test_audit_accepts_full_matrix_without_opening_capture_bytes(
    synthetic_evidence, monkeypatch
):
    driver, report, evidence = synthetic_evidence
    open_fd = os.open

    def text_only(path, *args, **kwargs):
        assert not str(path).endswith((".db", ".png")), (
            "audit must not read captures or databases"
        )
        return open_fd(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", text_only)
    driver["audit_report"](report, evidence, REVISION)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("snapshot_sha256", "a" * 64),
        ("board_count", "/private/board.db"),
        ("board_count", "https://private.invalid/board/opaque-id"),
        ("board_count", '{"actor":"PRIVATE_ACTOR"}'),
        ("revision", "b" * 40),
        ("candidate_thresholds", {"PRIVATE_TEXT": True}),
        ("board_count", True),
        ("board_count", -1),
        ("source_wal_mode_verified", False),
        ("board_id", "PRIVATE_ID"),
    ],
)
def test_audit_rejects_non_allowlisted_report(synthetic_evidence, key, value):
    driver, report, evidence = synthetic_evidence
    payload = json.loads(report.read_text())
    report.write_text(json.dumps({**payload, key: value}))
    with pytest.raises(driver["CheckFailed"], match="^report_allowlist$"):
        driver["audit_report"](report, evidence, REVISION)


@pytest.mark.parametrize(
    "fault",
    [
        "secret",
        "html",
        "mode",
        "link",
        "report-link",
        "directory-mode",
        "count",
        "manifest-count",
        "manifest-path",
        "extra-db",
        "missing-evidence",
    ],
)
def test_audit_rejects_unsafe_evidence(synthetic_evidence, monkeypatch, fault):
    driver, report, evidence = synthetic_evidence
    png = next(evidence.glob("*.png"))
    manifest = evidence / "manifest.json"
    match fault:
        case "secret":
            # A valid token in an otherwise allowed artifact must still block.
            monkeypatch.setenv(
                "NM_BOARD_RELEASE_FORBIDDEN", f"synthetic-not-present\n{REVISION}"
            )
        case "html":
            panel = next(evidence.glob("*.html"))
            panel.write_text(panel.read_text() + '<img src="file:///private/board.db">')
        case "mode":
            png.chmod(0o644)
        case "link":
            png.unlink()
            png.symlink_to(report)
        case "report-link":
            old = report.rename(report.with_name("actual.json"))
            report.symlink_to(old)
        case "directory-mode":
            evidence.chmod(0o755)
        case "count":
            png.unlink()
        case "manifest-count" | "manifest-path":
            payload = json.loads(manifest.read_text())
            if fault == "manifest-count":
                payload["panels"].pop()
            else:
                payload["panels"][0]["captures"][0]["file"] = "../PRIVATE_ID.png"
            manifest.write_text(json.dumps(payload))
        case "extra-db":
            (evidence / "board.db").touch(mode=0o600)
        case "missing-evidence":
            evidence = evidence / "missing"
    with pytest.raises(
        driver["CheckFailed"], match="^(audit_content|audit_paths|evidence_matrix)$"
    ):
        driver["audit_report"](report, evidence, REVISION)


def _set_source_fault(fault, data, status, monkeypatch):
    match status:
        case "missing" | "symlink" | "not_regular":
            fault.unlink()
            if status == "symlink":
                fault.symlink_to(data / "PRIVATE_DANGLING_TARGET")
            if status == "not_regular":
                fault.mkdir()
        case "empty":
            fault.write_bytes(b"")
        case "multiple_links":
            (data / "PRIVATE_ALIAS").hardlink_to(fault)
        case "unreadable":
            monkeypatch.setattr(os, "access", lambda path, _: path != fault)
        case "unavailable":
            lstat = Path.lstat

            def inspect(path):
                if path == fault:
                    raise PermissionError(str(fault))
                return lstat(path)

            monkeypatch.setattr(Path, "lstat", inspect)
        case "present":
            fault.symlink_to(data / "PRIVATE_DANGLING_TARGET")


@pytest.mark.parametrize("command", ["locate", "rehearse"])
def test_release_accepts_checkpointed_source(
    source, tmp_path, monkeypatch, capsys, command
):
    path, writer, _ = source
    assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    wal, shm = (Path(f"{path}-{suffix}") for suffix in ("wal", "shm"))
    assert wal.stat().st_size == 0 < shm.stat().st_size
    driver = runpy.run_path(str(DRIVER))
    before = [driver["_file_state"](p) for p in (path, wal, shm)]
    config = tmp_path / "PRIVATE_CONFIG"
    config.mkdir()
    env = config / ".env"
    env.touch(mode=0o600)
    env.write_text(f"NM_DATA_DIR={path.parent.parent}\n")
    scratch = tmp_path / "PRIVATE_SCRATCH"
    scratch.mkdir(mode=0o700)
    args = [str(DRIVER), command, "--config-root", str(config)]
    if command == "rehearse":
        args += ["--scratch", str(scratch), "--revision", REVISION]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.delenv("_NM_BOARD_RELEASE_SANDBOX", raising=False)
    globals_ = driver["main"].__globals__
    monkeypatch.setitem(globals_, "prove_revision", lambda _: REVISION)
    monkeypatch.setitem(globals_, "prove_wal_vfs", lambda: None)
    monkeypatch.setitem(globals_, "_sandbox_verified", lambda _: True)

    # Run the guarded command in-process. The macOS capability test exercises the sandbox.
    def guarded_run(*_, **__):
        with monkeypatch.context() as guard:
            guard.setenv("_NM_BOARD_RELEASE_SANDBOX", "1")
            assert driver["main"]() == 0

    monkeypatch.setitem(globals_, "_sandbox_run", guarded_run)
    code = None
    with suppress(driver["CheckFailed"]):
        code = driver["main"]()
    out, err = capsys.readouterr()
    assert [driver["_file_state"](p) for p in (path, wal, shm)] == before
    assert not Path(f"{path}-journal").exists()
    assert "PRIVATE_" not in out + err and str(path) not in out + err
    assert not err
    assert code == 0, f"{command} must accept a valid checkpointed WAL source"
    if command == "locate":
        assert json.loads(out) == {
            "candidate_ready": True,
            "source_wal_read_only": True,
            "database_status": "ready",
            "wal_status": "empty",
            "shm_status": "ready",
            "rollback_journal_status": "absent",
        }
        assert not list(scratch.iterdir())
    else:
        assert not out
        report_path = scratch / "rehearsal.json"
        assert list(scratch.iterdir()) == [report_path]
        assert report_path.stat().st_mode & 0o777 == 0o600
        raw = report_path.read_text()
        assert "PRIVATE_" not in raw and str(path) not in raw
        report = json.loads(raw)
        assert report["board_count"] == report["rendered_board_count"] == 3
        assert report["semantic_element_count"] > 0
        assert report["operation_count"] > 0
        assert report["source_wal_mode_verified"] is True
        assert all(report[flag] is True for flag in driver["FLAGS"])


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS sandbox-exec")
@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("source_files", "source_files"),
        ("source_read_only", "source_read_only"),
        ("source_sandbox", "source_sandbox"),
        ("private_paths", "private_paths"),
        ("online_backup", "online_backup"),
        ("migrate", "migration"),
        ("_element_facts", "semantic_elements"),
        ("_render_metrics", "reconciliation"),
        ("_validate_report", "report_allowlist"),
        ("history_mapping", "history_mapping"),
        ("idempotence", "idempotence"),
        ("private_report", "private_report"),
        ("PRIVATE_UNKNOWN_CHECK", "unexpected_or_interrupted"),
        ("status", "unexpected_or_interrupted"),
        ("signal", "unexpected_or_interrupted"),
        ("interrupt", "unexpected_or_interrupted"),
        ("exception", "unexpected_or_interrupted"),
        ("profile", "unexpected_or_interrupted"),
    ],
)
def test_rehearse_scrubs_guarded_child_status(
    source, tmp_path, monkeypatch, capfd, fault, expected
):
    path, _, _ = source
    config = tmp_path / "PRIVATE_CONFIG"
    config.mkdir(mode=0o700)
    env = config / ".env"
    env.touch(mode=0o600)
    env.write_text(f"NM_DATA_DIR={path.parent.parent}\n")
    scratch = tmp_path / "PRIVATE_SCRATCH"
    scratch.mkdir(mode=0o700)
    monkeypatch.delenv("_NM_BOARD_RELEASE_SANDBOX", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(DRIVER),
            "rehearse",
            "--config-root",
            str(config),
            "--scratch",
            str(scratch),
            "--revision",
            REVISION,
        ],
    )
    driver = runpy.run_path(str(DRIVER))
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    popen = subprocess.Popen

    def parent_trace(frame, event, _):
        if event == "call" and frame.f_code.co_name == "_source_command":
            frame.f_globals["prove_revision"] = lambda _: REVISION
            frame.f_globals["prove_wal_vfs"] = lambda: None

    def launch(command, **kwargs):
        if fault == "profile":
            Path(command[2]).write_text("(PRIVATE_INVALID_PROFILE)")
        # Inject at the guarded command, after the real CLI has entered the child.
        return popen(
            [
                *command[:5],
                "-c",
                """
import os, runpy, signal, sys
fault, private_path = sys.argv[1:3]
phase_fault = fault in ('migrate', '_element_facts', '_render_metrics', '_validate_report')
sys.argv = sys.argv[3:]
def fail(frame, event, arg):
    name = frame.f_code.co_name
    if name == '_source_command':
        frame.f_globals['prove_revision'] = lambda _: sys.argv[-1]
    if name == '_guarded_command':
        print(private_path, flush=True)
        print('PRIVATE_CHILD_CONTENT', file=sys.stderr, flush=True)
        if phase_fault:
            return
        sys.settrace(None)
        if fault == 'status':
            sys.exit(79)
        if fault == 'signal':
            os.kill(os.getpid(), signal.SIGKILL)
        if fault == 'interrupt':
            os.kill(os.getpid(), signal.SIGTERM)
        if fault == 'exception':
            raise RuntimeError(private_path)
        if fault == 'source_sandbox':
            frame.f_globals['_sandbox_verified'] = lambda _: False
            return
        raise frame.f_globals['CheckFailed'](fault)
    if phase_fault and name == fault:
        raise RuntimeError(f'{private_path}: PRIVATE_CHILD_CONTENT')
sys.settrace(fail)
runpy.run_path(sys.argv[0], run_name='__main__')
""",
                fault,
                str(path),
                *command[5:],
            ],
            **kwargs,
        )

    monkeypatch.setattr(subprocess, "Popen", launch)
    paths = driver["_wal_paths"](path)
    before = [driver["_file_state"](p) for p in paths]
    trace = sys.gettrace()
    sys.settrace(parent_trace)
    try:
        with pytest.raises(SystemExit) as exit_:
            runpy.run_path(str(DRIVER), run_name="__main__")
    finally:
        sys.settrace(trace)
    assert exit_.value.code == f"release check failed: {expected}"
    assert capfd.readouterr() == ("", "")
    assert [driver["_file_state"](p) for p in paths] == before
    assert not list(scratch.iterdir())


@pytest.mark.parametrize(
    ("suffix", "status"),
    [
        ("-wal", "missing"),
        ("-wal", "symlink"),
        ("-shm", "symlink"),
        ("-shm", "not_regular"),
        ("-shm", "empty"),
        ("-shm", "multiple_links"),
        ("-wal", "multiple_links"),
        ("-wal", "unreadable"),
        ("-wal", "unavailable"),
        ("", "missing"),
        ("", "empty"),
        ("-wal", "empty"),
        ("-journal", "present"),
        ("-journal", "unavailable"),
        ("", "ready"),
    ],
)
def test_locate_source_readiness(tmp_path, monkeypatch, capsys, suffix, status):
    driver = runpy.run_path(str(DRIVER))
    config_root = tmp_path / "PRIVATE_CONFIG"
    config_root.mkdir()
    env = config_root / ".env"
    env.touch(mode=0o600)
    data = tmp_path / "PRIVATE_DATA"
    env.write_text(f"NM_DATA_DIR={data}\nPRIVATE_KEY=PRIVATE_VALUE\n")
    source = data / "board/board.db"
    source.parent.mkdir(parents=True)
    for ending in ("", "-wal", "-shm"):
        Path(f"{source}{ending}").write_text("PRIVATE_BYTES")
    fault = Path(f"{source}{suffix}")
    if suffix == "-wal" and status in {"multiple_links", "unreadable"}:
        fault.write_bytes(b"")
    _set_source_fault(fault, data, status, monkeypatch)

    phases = []
    globals_ = driver["main"].__globals__
    monkeypatch.delenv("_NM_BOARD_RELEASE_SANDBOX", raising=False)
    monkeypatch.setitem(globals_, "prove_revision", lambda _: REVISION)
    monkeypatch.setitem(globals_, "prove_wal_vfs", lambda: phases.append("vfs"))
    monkeypatch.setitem(
        globals_, "_sandbox_run", lambda *_, **__: phases.append("sandbox")
    )
    args = [str(DRIVER), "locate", "--config-root", str(config_root)]
    monkeypatch.setattr(sys, "argv", args)
    code = None
    with suppress(driver["CheckFailed"]):
        code = driver["main"]()
    out, err = capsys.readouterr()
    assert "PRIVATE_" not in out + err
    assert not err
    assert out, f"locate must emit scrubbed JSON for {suffix}: {status}"
    keys = {
        "": "database_status",
        "-wal": "wal_status",
        "-shm": "shm_status",
        "-journal": "rollback_journal_status",
    }
    ready = status == "ready" or (suffix, status) == ("-wal", "empty")
    expected = {
        "candidate_ready": ready,
        "source_wal_read_only": ready,
        "database_status": "ready",
        "wal_status": "ready",
        "shm_status": "ready",
        "rollback_journal_status": "absent",
    }
    expected[keys[suffix]] = status
    assert json.loads(out) == expected
    assert code == (0 if ready else 1)
    assert phases == (["vfs", "sandbox"] if ready else [])
    if not ready:
        args[1] = "rehearse"
        args.extend(
            ["--scratch", str(tmp_path / "PRIVATE_SCRATCH"), "--revision", REVISION]
        )
        with pytest.raises(driver["CheckFailed"], match="^source_files$"):
            driver["main"]()
        assert not phases
        assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("fault", ["mode", "symlink", "relative", "malformed"])
def test_locate_rejects_unsafe_config_without_disclosing_it(
    tmp_path, monkeypatch, capsys, fault
):
    driver = runpy.run_path(str(DRIVER))
    env = tmp_path / ".env"
    env.touch(mode=0o600)
    env.write_text(
        "NM_DATA_DIR=PRIVATE_PATH\n" if fault == "relative" else "PRIVATE_CONTENT\n"
    )
    if fault == "mode":
        env.chmod(0o644)
    if fault == "symlink":
        env.symlink_to(env.rename(tmp_path / "actual.env"))
    monkeypatch.setattr(
        sys, "argv", [str(DRIVER), "locate", "--config-root", str(tmp_path)]
    )
    globals_ = driver["main"].__globals__
    monkeypatch.setitem(globals_, "prove_revision", lambda _: REVISION)
    monkeypatch.setitem(globals_, "prove_wal_vfs", lambda: None)
    assert driver["main"]() == 1
    out, err = capsys.readouterr()
    assert not err
    assert json.loads(out) == {
        "candidate_ready": False,
        "source_wal_read_only": False,
        "database_status": "not_checked",
        "wal_status": "not_checked",
        "shm_status": "not_checked",
        "rollback_journal_status": "not_checked",
    }
