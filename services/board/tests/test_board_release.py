import gzip
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core import backup
from nm_svc_board import layout, migration, storage
from nm_svc_board.app import app
from test_board import API, create, freedraw, rectangle, text
from test_board_migration import old_board, orphan_history, v1  # noqa: F401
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


def publish(path, root):
    published = root / "nm-backup-20261205T123456.123456Z"
    published.mkdir(mode=0o700, parents=True, exist_ok=True)
    snapshot = published / "board.db"
    snapshot.touch(mode=0o600)
    backup._snapshot(path, snapshot)
    return published


@pytest.fixture
def source(v1):  # noqa: F811
    path = Path(os.environ["NM_DATA_DIR"]) / "board/board.db"
    with closing(sqlite3.connect(path)) as writer:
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
        yield path, writer, (ident, private)


@pytest.fixture
def rehearsal(tmp_path, monkeypatch):
    driver = runpy.run_path(str(DRIVER))
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.setitem(
        driver["rehearse"].__globals__, "_sandbox_run", driver["_check_copy"]
    )
    monkeypatch.setitem(
        driver["rehearse"].__globals__, "_prove_sandbox", lambda _: None
    )

    def run(path):
        published = publish(path, tmp_path / "backup")
        try:
            driver["rehearse"](published, scratch, REVISION)
            report = scratch / "rehearsal.json"
            value = json.loads(report.read_text())
            report.unlink()
            return value
        finally:
            assert not list(scratch.iterdir())

    return driver, run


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
    source, rehearsal, monkeypatch, loss, check_name
):
    driver, rehearse = rehearsal
    path, writer, _ = source
    before = list(writer.iterdump())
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
        rehearse(path)
    assert list(writer.iterdump()) == before


@pytest.mark.parametrize("fault", ["namespace", "hash", "probe_order"])
def test_rehearsal_rejects_allocator_contract_mutation(
    tmp_path, monkeypatch, fault, rehearsal
):
    fixture = Path(__file__).with_name("fixtures") / "v1-cutover.db.gz"
    source = tmp_path / "data/board/board.db"
    source.parent.mkdir(parents=True)
    source.write_bytes(gzip.decompress(fixture.read_bytes()))
    source.chmod(0o600)
    driver, rehearse = rehearsal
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
        rehearse(source)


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
    source, rehearsal, monkeypatch, wrong_facts
):
    path, writer, (board, _) = source
    before = list(writer.iterdump())
    driver, rehearse = rehearsal
    stage = migration._stage

    def lossy_stage(db, boards, events, turns, scenes):
        # Simulate a self-consistent converter defect; staging alone cannot catch it.
        elements, human_count, _ = scenes[board]
        scenes[board] = elements, human_count, wrong_facts
        stage(db, boards, events, turns, scenes)

    monkeypatch.setattr(migration, "_stage", lossy_stage)
    with pytest.raises(driver["CheckFailed"], match="^legacy_group_facts$"):
        rehearse(path)
    assert list(writer.iterdump()) == before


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
    replace = os.replace
    staged = []

    def inspect_pending(name, target, *, src_dir_fd, dst_dir_fd):
        path = tmp_path / name
        assert target == final.name and not final.exists()
        assert path.read_text() == wire and path.stat().st_mode & 0o777 == 0o600
        staged.append(path)
        if error:
            raise error("PRIVATE_REPORT_ERROR")
        return replace(name, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "replace", inspect_pending)
    with driver["_directory"](tmp_path) as directory:
        if error:
            expected = (
                KeyboardInterrupt
                if error is KeyboardInterrupt
                else driver["CheckFailed"]
            )
            with pytest.raises(expected):
                driver["_publish_report"](directory, wire)
            assert not final.exists(), (
                "failed publication must not leave a final report"
            )
        else:
            driver["_publish_report"](directory, wire)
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
def test_rejects_cutover_drift(source, rehearsal, monkeypatch, sql, expected):
    driver, rehearse = rehearsal
    original = migration.migrate

    def corrupt(*, database):
        cleanup = original(database=database)
        with closing(storage._connection(database)) as db, db:
            db.execute(sql)
        return cleanup

    monkeypatch.setattr(migration, "migrate", corrupt)
    with pytest.raises(driver["CheckFailed"], match=f"^{expected}$"):
        rehearse(source[0])
    assert migration._schema(source[1]) == migration._known()[0]


def test_rejects_second_migration_drift(source, rehearsal, monkeypatch):
    driver, rehearse = rehearsal
    original = migration.migrate

    def corrupt_on_rerun(*, database):
        with closing(storage._connection(database)) as db:
            if migration._schema(db) == migration._known()[3]:
                with db:
                    db.execute("DELETE FROM board_operations WHERE cursor = 1")
        return original(database=database)

    monkeypatch.setattr(migration, "migrate", corrupt_on_rerun)
    with pytest.raises(driver["CheckFailed"], match="^idempotence$"):
        rehearse(source[0])


def test_refuses_unsafe_paths_and_imports_before_acquisition(
    source, tmp_path, monkeypatch
):
    driver = runpy.run_path(str(DRIVER))
    path, _, _ = source
    published = publish(path, tmp_path / "backup")
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(scratch)
    inside = published / "scratch"
    inside.mkdir(mode=0o700)
    (scratch / "nonempty").touch()

    def unexpected(*_):
        pytest.fail("unsafe rehearsal attempted acquisition")

    monkeypatch.setitem(driver["rehearse"].__globals__, "_copy_board", unexpected)
    for dest in (path, link, inside, scratch):
        with pytest.raises(driver["CheckFailed"], match="^private_paths$"):
            driver["rehearse"](published, dest, REVISION)
    monkeypatch.setattr(migration, "__file__", str(tmp_path / "wrong.py"))
    with pytest.raises(driver["CheckFailed"], match="^candidate_imports$"):
        driver["rehearse"](published, scratch, REVISION)


@pytest.mark.parametrize(
    "failure", ["v1_schema", "migration", "production_render", "candidate_metrics"]
)
def test_redacts_errors_and_cleans_private_copy(
    source, rehearsal, monkeypatch, failure
):
    driver, rehearse = rehearsal
    path, writer, _ = source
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
        rehearse(path)
    if failure == "candidate_metrics":
        assert render_calls and any(e.get("customData") for e in render_calls[-1])
    assert list(writer.iterdump()) == before


def test_release_preserves_large_overlapping_group_facts(v1, tmp_path, rehearsal):  # noqa: F811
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
    driver, rehearse = rehearsal
    try:
        report = rehearse(path)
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


def test_exact_v1_persisted_domain_rehearses(tmp_path, monkeypatch, rehearsal):
    fixture = Path(__file__).with_name("fixtures") / "v1-cutover.db.gz"
    source = tmp_path / "data/board/board.db"
    source.parent.mkdir(parents=True)
    source.write_bytes(gzip.decompress(fixture.read_bytes()))
    source.chmod(0o600)
    driver, rehearse = rehearsal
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
        report = rehearse(source)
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

    def retry(*, database):
        if not attempts:
            with pytest.raises(
                sqlite3.OperationalError, match="forced install interruption"
            ):
                migrate(database=database)
        return migrate(database=database)

    monkeypatch.setattr(migration, "_install", interrupted)
    monkeypatch.setattr(migration, "migrate", retry)
    repeated = rehearse(source)
    assert repeated["idempotent"]
    assert len(attempts) == 2 and len(attempts[0]) == 9
    assert baseline[0] == attempts[0] == attempts[1]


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
                "orphan_cleanup": [],
                "orphan_cleanup_count": 0,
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
        ("integrity", False),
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


@pytest.fixture
def rehearsal_command(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    driver = runpy.run_path(str(DRIVER))
    monkeypatch.setitem(
        driver["main"].__globals__, "prove_revision", lambda _: REVISION
    )

    def run(published):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                str(DRIVER),
                "rehearse",
                "--backup-set",
                str(published),
                "--scratch",
                str(scratch),
                "--revision",
                REVISION,
            ],
        )
        return driver["main"]()

    return driver, run, scratch


@pytest.mark.parametrize(
    ("fault", "stage"),
    [
        ("pending", "backup_set"),
        ("malformed", "backup_set"),
        ("set_link", "backup_set"),
        ("missing", "backup_board"),
        ("link", "backup_board"),
        ("directory", "backup_board"),
        ("fifo", "backup_board"),
        ("hardlink", "backup_board"),
        ("corrupt", "integrity"),
        ("set_mode", "backup_set"),
        ("board_mode", "backup_board"),
        ("journal", "backup_set"),
        ("sidecar", "backup_set"),
        ("extra_link", "backup_set"),
        ("unknown_service", "backup_set"),
        ("invalid_service", "backup_set"),
        ("foreign_owner", "backup_board"),
        ("dot_component", "backup_set"),
    ],
)
def test_backup_set_command_refuses_invalid_input(
    source, rehearsal_command, tmp_path, monkeypatch, capsys, fault, stage
):
    driver, run, scratch = rehearsal_command
    path, _, _ = source
    root = tmp_path / "PRIVATE_BACKUP_ROOT"
    published = publish(path, root)
    snapshot = published / "board.db"
    original_set = published
    match fault:
        case "pending" | "malformed":
            published = root / (
                ".pending-PRIVATE"
                if fault == "pending"
                else "nm-backup-20260230T123456.123456Z"
            )
            original_set.rename(published)
            snapshot = published / "board.db"
        case "set_link":
            moved = original_set.rename(root / "PRIVATE_REAL_SET")
            original_set.symlink_to(moved, target_is_directory=True)
        case "missing" | "link" | "directory" | "fifo":
            snapshot.unlink()
            if fault == "link":
                snapshot.symlink_to(path)
            if fault == "directory":
                snapshot.mkdir()
            if fault == "fifo":
                os.mkfifo(snapshot)
        case "hardlink":
            (root / "PRIVATE_ALIAS").hardlink_to(snapshot)
        case "set_mode":
            published.chmod(0o755)
        case "board_mode":
            snapshot.chmod(0o644)
        case "journal" | "sidecar" | "unknown_service" | "invalid_service":
            name = {
                "journal": "board.db-journal",
                "sidecar": "board.db-wal",
                "unknown_service": "unknown-private-service.db",
                "invalid_service": "Invalid_Name.db",
            }[fault]
            (published / name).touch(mode=0o600)
        case "extra_link":
            (published / "PRIVATE_LINK").symlink_to(path)
        case "foreign_owner":
            real_stat = os.stat

            def foreign(name, *args, **kwargs):
                info = real_stat(name, *args, **kwargs)
                if name == "board.db" and kwargs.get("dir_fd") is not None:
                    values = list(info)
                    values[4] = os.getuid() + 1
                    return os.stat_result(values)
                return info

            monkeypatch.setattr(os, "stat", foreign)
        case "dot_component":
            published = f"{root}/./{published.name}"
        case "corrupt":
            snapshot.write_bytes(b"PRIVATE_CORRUPT_CONTENT")

    def unexpected(*args):
        if fault == "corrupt":
            return driver["_check_copy"](*args)
        pytest.fail("invalid backup reached migration")

    monkeypatch.setitem(driver["main"].__globals__, "_sandbox_run", unexpected)
    monkeypatch.setitem(driver["main"].__globals__, "_prove_sandbox", lambda _: None)
    with pytest.raises(driver["CheckFailed"], match=f"^{stage}$"):
        run(published)
    assert capsys.readouterr() == ("", "")
    assert not list(scratch.iterdir())


def test_backup_set_command(
    source, rehearsal_command, synthetic_evidence, tmp_path, monkeypatch, capsys
):
    driver, run, scratch = rehearsal_command
    path, writer, ids = source
    with writer:
        cleanup = orphan_history(writer, 2)
    published = publish(path, tmp_path / "PRIVATE_BACKUP_ROOT")
    snapshot = published / "board.db"
    with closing(sqlite3.connect(snapshot)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    native = driver["_sandbox_run"]
    migrated = []
    sqlite_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        # ":memory:" opens no file; migration._known() uses it on a cold cache.
        assert database == ":memory:" or database.startswith(scratch.as_uri() + "/"), (
            "SQLite must only open the private copy"
        )
        return sqlite_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)

    spawn = subprocess.Popen

    def inspect_launch(argv, **kwargs):
        if argv[0] == "/usr/bin/sandbox-exec":
            assert set(kwargs["env"]) == {"PATH", "TMPDIR", "BUN_CONFIG_NO_DOTENV"}
            assert all(value not in str((argv, kwargs["env"])) for value in private)
            assert kwargs["close_fds"] and kwargs["stdout"] == subprocess.DEVNULL
            assert kwargs["stderr"] == subprocess.DEVNULL
        return spawn(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", inspect_launch)

    def inspect_copy(work, revision, fd):
        copy = work / "board.db"
        assert copy.stat().st_mode & 0o777 == 0o600
        assert copy.read_bytes() == original_bytes
        profile = driver["_sandbox_profile"](work)
        assert all(value not in profile for value in private)
        assert "(deny default" in profile
        migrated.append(work)
        if sys.platform == "darwin":
            native(work, revision, fd)
        else:
            driver["_check_copy"](work, revision)

    private = (*ids, "PRIVATE_", str(published), published.name)
    original_bytes = snapshot.read_bytes()
    info = snapshot.stat()
    monkeypatch.setitem(driver["main"].__globals__, "_sandbox_run", inspect_copy)
    if sys.platform != "darwin":
        monkeypatch.setitem(
            driver["main"].__globals__, "_prove_sandbox", lambda _: None
        )
    assert run(published) == 0
    assert capsys.readouterr() == ("", "")
    report = scratch / "rehearsal.json"
    wire = report.read_text()
    driver["audit_report"](report, synthetic_evidence[2], REVISION)
    assert json.loads(wire) == {
        "revision": REVISION,
        "orphan_cleanup": cleanup,
        "orphan_cleanup_count": 2,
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
        "imported_undo_blocked": True,
        "candidate_gate_passed": True,
        "idempotent": True,
        "candidate_thresholds": dict.fromkeys(driver["THRESHOLDS"], True),
    }
    assert all(value not in wire for value in private)
    assert len(migrated) == 1 and not migrated[0].exists()
    after = snapshot.stat()
    # The filesystem may advance access time on read; no metadata is written.
    assert (
        after.st_mode,
        after.st_ino,
        after.st_dev,
        after.st_nlink,
        after.st_uid,
        after.st_gid,
        after.st_size,
    ) == (
        info.st_mode,
        info.st_ino,
        info.st_dev,
        info.st_nlink,
        info.st_uid,
        info.st_gid,
        info.st_size,
    )
    assert after.st_mtime_ns == info.st_mtime_ns
    assert after.st_ctime_ns == info.st_ctime_ns
    assert snapshot.read_bytes() == original_bytes
    assert list(published.iterdir()) == [snapshot]


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native sandbox-exec")
def test_sandbox_denies_unrelated_reads(tmp_path):
    driver = runpy.run_path(str(DRIVER))
    work = tmp_path / "private"
    work.mkdir(mode=0o700)
    repo = DRIVER.parents[3]
    with (
        tempfile.TemporaryDirectory(dir=repo, prefix=".board-probe-") as checkout,
        tempfile.NamedTemporaryFile(
            dir=repo / "web/node_modules", prefix="private-probe-", suffix=".json"
        ) as ignored,
    ):
        ignored.write(b"PRIVATE_SENTINEL")
        ignored.flush()
        sentinels = [
            # An unlisted file in an ancestor of the allowed work directory.
            tmp_path / "unrelated",
            tmp_path / "Volumes/disposable/.env",
            Path(checkout) / ".env",
            Path(checkout) / "secrets/token",
            Path(ignored.name),
            tmp_path / "nm-backup-20261205T123456.123456Z/board.db",
        ]
        for path in sentinels:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("PRIVATE_SENTINEL")
        alias = work / "outside-alias"
        alias.symlink_to(sentinels[0])
        sentinels.append(alias)
        result = subprocess.run(
            [
                "/usr/bin/sandbox-exec",
                "-p",
                driver["_sandbox_profile"](work),
                str(Path(sys.executable).resolve()),
                "-ISBc",
                """
import socket, sys
for path in sys.argv[1:]:
    try:
        with open(path) as file:
            file.read()
    except PermissionError:
        continue
    raise SystemExit(33)
with socket.socket() as sock:
    try:
        sock.bind(('127.0.0.1', 0))
    except PermissionError:
        pass
    else:
        raise SystemExit(34)
""",
                *map(str, sentinels),
            ],
            check=False,
            capture_output=True,
            env={},
            cwd=work,
            timeout=15,
        )
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b""), (
        "confined child read an unrelated sentinel or failed to start"
    )


@pytest.mark.parametrize(
    "subject", ["backup_ancestor", "backup_set", "board", "scratch_ancestor", "scratch"]
)
def test_rehearsal_refuses_replacement(source, tmp_path, monkeypatch, capsys, subject):
    driver = runpy.run_path(str(DRIVER))
    published = publish(source[0], tmp_path / "PRIVATE_BACKUP")
    scratch = tmp_path / "PRIVATE_DESTINATION" / "scratch"
    scratch.mkdir(parents=True, mode=0o700)
    victim = {
        "backup_ancestor": published.parent,
        "backup_set": published,
        "board": published / "board.db",
        "scratch_ancestor": scratch.parent,
        "scratch": scratch,
    }[subject]
    donor = tmp_path / "authenticated-original"
    substitute = tmp_path / "replace-with"
    if subject == "backup_ancestor":
        publish(source[0], substitute)
    elif subject == "backup_set":
        substitute.mkdir(mode=0o700)
        (substitute / "board.db").write_bytes((published / "board.db").read_bytes())
        (substitute / "board.db").chmod(0o600)
    elif subject == "board":
        substitute.write_bytes(victim.read_bytes())
        substitute.chmod(0o600)
    else:
        substitute.mkdir(mode=0o700)
        if subject == "scratch_ancestor":
            (substitute / scratch.name).mkdir(mode=0o700)
    original_open, original_iterdir = os.open, Path.iterdir
    swapped = False

    def swap():
        nonlocal swapped
        if not swapped:
            swapped = True
            victim.rename(donor)
            substitute.rename(victim)

    def replace_on_open(path, flags, *args, dir_fd=None):
        if (
            dir_fd is not None
            and path == victim.name
            or subject.startswith("backup")
            and path == published
        ):
            swap()
        return original_open(path, flags, *args, dir_fd=dir_fd)

    def replace_on_iterdir(path):
        if subject.startswith("scratch") and path == scratch:
            swap()
        return original_iterdir(path)

    monkeypatch.setattr(os, "open", replace_on_open)
    monkeypatch.setattr(Path, "iterdir", replace_on_iterdir)
    stages = {
        "board": "backup_board",
        "backup_ancestor": "backup_set",
        "backup_set": "backup_set",
    }
    monkeypatch.setitem(
        driver["rehearse"].__globals__,
        "_sandbox_run",
        lambda *_: pytest.fail("replacement reached child"),
    )
    with pytest.raises(
        driver["CheckFailed"], match=f"^{stages.get(subject, 'private_paths')}$"
    ):
        driver["rehearse"](published, scratch, REVISION)
    assert swapped and capsys.readouterr() == ("", "")
    assert not list(scratch.iterdir())
    if subject.startswith("scratch"):
        assert not list(
            (donor / "scratch" if subject == "scratch_ancestor" else donor).iterdir()
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native sandbox-exec")
def test_launcher_refuses_replaced_staging_directory(
    source, tmp_path, monkeypatch, capsys
):
    driver = runpy.run_path(str(DRIVER))
    published = publish(source[0], tmp_path / "PRIVATE_BACKUP")
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    detached = tmp_path / "detached"
    observed = []
    profile = driver["_sandbox_profile"]

    def replace_after_profile(work):
        policy = profile(work)
        work.rename(detached)
        work.mkdir(mode=0o700)
        (work / "sentinel").write_text("replacement is not owned by the rehearsal")
        observed.append(work)
        return policy

    monkeypatch.setitem(
        driver["_sandbox_run"].__globals__, "_sandbox_profile", replace_after_profile
    )
    original = subprocess.Popen

    def refuse_launch(command, **kwargs):
        if command[0] == "/usr/bin/sandbox-exec":
            pytest.fail("changed cwd reached launch")
        return original(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", refuse_launch)
    with pytest.raises(driver["CheckFailed"], match="^private_paths$"):
        driver["rehearse"](published, scratch, REVISION)
    assert len(observed) == 1 and capsys.readouterr() == ("", "")
    assert not list(detached.iterdir())
    assert {p.name for p in observed[0].iterdir()} == {"sentinel"}


def test_rehearsal_reports_only_preexisting_orphan_keys(source, rehearsal, capsys):
    driver, rehearse = rehearsal
    path, writer, _ = source
    with writer:
        expected = orphan_history(writer, 2)
    try:
        report = rehearse(path)
    except driver["CheckFailed"] as exc:
        pytest.fail(
            f"pre-existing orphan history must be rehearsable: {exc}", pytrace=False
        )
    assert report["orphan_cleanup"] == expected
    assert report["orphan_cleanup_count"] == 2
    assert report["event_count"] == 11
    assert "PRIVATE_ORPHAN" not in json.dumps(report)
    assert capsys.readouterr() == ("", "")
    with driver["read_db"](path) as reader:
        assert reader.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert len(reader.execute("PRAGMA foreign_key_check").fetchall()) == 2


@pytest.mark.parametrize(
    "fault",
    ("count", "extra", "table", "id", "board_id", "order", "duplicate", "missing"),
)
def test_audit_rejects_orphan_cleanup_schema_mutation(synthetic_evidence, fault):
    driver, report, evidence = synthetic_evidence
    payload = json.loads(report.read_text())
    entries = [
        {"table": table, "id": 28, "board_id": "f" * 32}
        for table in ("board_changes", "board_events")
    ]
    payload.update(orphan_cleanup=entries, orphan_cleanup_count=2)
    report.write_text(json.dumps(payload))
    try:
        driver["audit_report"](report, evidence, REVISION)
    except driver["CheckFailed"]:
        pytest.fail(
            "audit must allow the exact private orphan cleanup schema", pytrace=False
        )
    if fault == "count":
        payload["orphan_cleanup_count"] = 1
    elif fault == "order":
        entries.reverse()
    elif fault == "duplicate":
        entries[1] = {**entries[0], "board_id": "e" * 32}
    elif fault == "missing":
        del payload["orphan_cleanup_count"]
    else:
        key, value = {
            "extra": ("summary", "PRIVATE_ORPHAN_TEXT"),
            "table": ("table", "boards"),
            "id": ("id", True),
            "board_id": ("board_id", "PRIVATE_ORPHAN_TEXT"),
        }[fault]
        entries[0][key] = value
    report.write_text(json.dumps(payload))
    with pytest.raises(driver["CheckFailed"], match="^report_allowlist$"):
        driver["audit_report"](report, evidence, REVISION)
