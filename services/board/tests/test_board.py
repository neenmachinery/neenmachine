import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core.manifest import discover
from nm_svc_board import render, storage
from nm_svc_board.app import app
from nm_svc_board.model import Author, BoardError
from nm_svc_board.scene import validate_scene

ROOT = Path(__file__).parents[3]


def common(identifier, kind, x=10, y=10, width=100, height=60):
    return {
        "id": identifier,
        "type": kind,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "angle": 0,
        "strokeColor": "#1f2023",
        "backgroundColor": "transparent",
        "fillStyle": "hachure",
        "strokeWidth": 1,
        "strokeStyle": "solid",
        "roughness": 1,
        "opacity": 100,
        "seed": 123,
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "boundElements": [],
        "locked": False,
    }


def rectangle(identifier="shape", **overrides):
    return {**common(identifier, "rectangle"), **overrides}


def text(identifier="label", value="hello", **overrides):
    return {
        **common(identifier, "text", width=120, height=30),
        "fontSize": 20,
        "fontFamily": 1,
        "text": value,
        "textAlign": "left",
        "verticalAlign": "top",
        "containerId": None,
        "originalText": value,
        "autoResize": True,
        "lineHeight": 1.25,
        **overrides,
    }


def arrow(identifier="arrow", **overrides):
    return {**line(identifier, kind="arrow", endArrowhead="arrow"), **overrides}


def line(identifier="line", kind="line", **overrides):
    return {
        **common(identifier, kind),
        "points": [[0, 0], [100, 60]],
        "lastCommittedPoint": None,
        "startBinding": None,
        "endBinding": None,
        "startArrowhead": None,
        "endArrowhead": None,
        "elbowed": False,
        **overrides,
    }


def freedraw(identifier="stroke", **overrides):
    return {
        **common(identifier, "freedraw"),
        "points": [[0, 0], [100, 60]],
        "lastCommittedPoint": None,
        "pressures": [],
        "simulatePressure": True,
        **overrides,
    }


@pytest.fixture
def client():
    with TestClient(app) as value:
        yield value


def create(client, title="system sketch"):
    response = client.post("/board/api/boards", json={"title": title})
    assert response.status_code == 201, response.text
    return response.json()


def test_health_create_list_document_restart_and_no_store(client):
    health = client.get("/board/healthz")
    assert health.status_code == 200
    assert health.headers["cache-control"] == "no-store"

    board = create(client)
    assert board["version"] == 1
    assert board["elements"] == []
    assert board["turn"] == {"state": "human", "turn_id": None, "agent": None}
    assert board["image"]["url"].endswith("render.png?version=1")

    listing = client.get("/board/api/boards").json()
    assert listing["total"] == 1
    assert listing["items"][0]["id"] == board["id"]
    storage.initialize()
    assert (
        client.get(f"/board/api/boards/{board['id']}/document").json()["version"] == 1
    )


def test_request_guard_json_contract_and_agent_scene_rejection(client):
    denied = client.post(
        "/board/api/boards",
        json={"title": "cross origin"},
        headers={"Origin": "https://evil.invalid"},
    )
    assert denied.status_code == 403
    assert (
        client.post(
            "/board/api/boards", content="{}", headers={"content-type": "text/plain"}
        ).status_code
        == 415
    )
    assert (
        client.post("/board/api/boards", json={"title": "x", "extra": True}).json()[
            "code"
        ]
        == "invalid_request"
    )
    agent = client.post(
        "/board/api/boards",
        json={"title": "agent sketch"},
        headers={"X-Neenmachine-Author": "zeta-board"},
    )
    assert agent.status_code == 201
    denied_save = client.put(
        f"/board/api/boards/{agent.json()['id']}/human",
        json={"version": 1, "elements": []},
        headers={"X-Neenmachine-Author": "zeta-board"},
    )
    assert (denied_save.status_code, denied_save.json()["code"]) == (
        403,
        "agent_cannot_edit_scene",
    )


def test_schema_has_one_turn_owner_and_partial_unique_index(client):
    board = create(client)
    with storage._connection() as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(boards)")}
        assert not columns & {"turn_state", "turn_id", "agent_name"}
        index_sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'board_turns_one_open'"
        ).fetchone()[0]
        assert "WHERE state IN ('waiting','active')" in index_sql
        values = ("turn-1", board["id"], "waiting", None, 1, "{}", "{}", 1, "")
        db.execute(
            "INSERT INTO board_turns(id,board_id,state,agent_name,base_version,base_structure_json,base_layout_json,last_version,summary,created_at) VALUES (?,?,?,?,?,?,?,?,?,datetime('now'))",
            values,
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO board_turns(id,board_id,state,agent_name,base_version,base_structure_json,base_layout_json,last_version,summary,created_at) VALUES (?,?,?,?,?,?,?,?,?,datetime('now'))",
                ("turn-2", board["id"], "active", "agent", 1, "{}", "{}", 1, ""),
            )
        db.commit()
    document = client.get(f"/board/api/boards/{board['id']}/document").json()
    assert document["turn"] == {
        "state": "agent_waiting",
        "turn_id": "turn-1",
        "agent": None,
    }


def test_human_save_preserves_canonical_order_and_reports_glyph_warning(client):
    board = create(client)
    shape = rectangle("shape", boundElements=[{"id": "label", "type": "text"}])
    label = text("label", "exact 😀", containerId="shape")
    scene = [shape, label]
    response = client.put(
        f"/board/api/boards/{board['id']}/human", json={"version": 1, "elements": scene}
    )
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["version"] == 2
    assert [element["id"] for element in saved["elements"]] == ["shape", "label"]
    assert saved["elements"] == scene
    warning = saved["image"]["warnings"][0]
    assert warning["code_points"] == ["U+1F600"]
    assert warning["replacement_count"] == 1
    read = client.get(f"/board/api/boards/{board['id']}/read").json()
    assert read["human_summary"]["text_content"] == ["exact 😀"]
    assert read["image"]["warnings"] == saved["image"]["warnings"]

    png = client.get(saved["image"]["url"])
    assert png.status_code == 200, png.text
    assert png.headers["content-type"] == "image/png"
    assert png.content.startswith(b"\x89PNG\r\n\x1a\n")
    stale = client.get(f"/board/api/boards/{board['id']}/render.png?version=1")
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_version")


def test_scene_filters_tombstones_and_rejects_unknown_external_content_bad_references_and_outliers():
    deleted = {"type": "image", "id": "gone", "isDeleted": True, "fileId": "external"}
    canonical, _ = validate_scene(
        [
            {
                **rectangle(),
                "version": 1,
                "versionNonce": 2,
                "updated": 3,
                "index": "a0",
            },
            deleted,
        ]
    )
    assert canonical == [rectangle()]
    with pytest.raises(BoardError, match="unknown field link"):
        validate_scene([{**rectangle(), "link": "https://example.invalid"}])
    with pytest.raises(BoardError, match="bound reference does not resolve"):
        validate_scene([rectangle(boundElements=[{"id": "missing", "type": "text"}])])
    with pytest.raises(BoardError, match="not bidirectional"):
        validate_scene(
            [rectangle(boundElements=[{"id": "label", "type": "text"}]), text()]
        )
    with pytest.raises(BoardError) as error:
        validate_scene([rectangle("origin"), rectangle("outlier", x=-10_000)])
    assert (error.value.status, error.value.body["code"]) == (413, "board_too_large")


def _assert_visual_present(element, svg):
    kind = element["type"]
    if kind in {"rectangle", "frame"}:
        assert svg.count("<rect") >= 2
    elif kind == "ellipse":
        assert "<ellipse" in svg
    elif kind == "diamond":
        assert "<polygon" in svg
    elif kind in {"line", "arrow", "freedraw"}:
        assert "<polyline" in svg
    else:
        assert f">{element['text']}</text>" in svg
    for position in ("start", "end"):
        arrowhead = element.get(f"{position}Arrowhead")
        if arrowhead is not None:
            assert f'data-arrowhead="{position}-{arrowhead}"' in svg


def test_risky_scene_cases_commit_with_visual_parity_or_reject_without_commit(client):
    arrowheads = (
        "arrow",
        "bar",
        "dot",
        "triangle",
        "triangle_outline",
        "circle",
        "circle_outline",
        "diamond",
        "diamond_outline",
        "crowfoot_one",
        "crowfoot_many",
        "crowfoot_one_or_many",
    )
    cases = [
        rectangle("rectangle", x=-2000, opacity=0),
        {**common("ellipse", "ellipse", x=2000), "opacity": 100},
        {**common("diamond", "diamond", width=0, height=0)},
        {**common("frame", "frame"), "name": "edge frame"},
        text("text", "edge text", fontSize=1, lineHeight=0.5),
        line("line-one", points=[[0, 0]]),
        line("line-two"),
        arrow("arrow-one", points=[[0, 0]], endArrowhead=None),
        arrow("arrow-two"),
        freedraw("freedraw-one", points=[[0, 0]]),
        freedraw("freedraw-two"),
        line(
            "line-rejected",
            points=[[0, 0]],
            startArrowhead="bar",
            endArrowhead="diamond",
        ),
        arrow(
            "arrow-rejected",
            points=[[0, 0], [0, 0]],
            startArrowhead="bar",
            endArrowhead="diamond",
        ),
        rectangle("coordinate-rejected", x=4097),
    ]
    cases.extend(
        line(
            f"line-{kind}",
            startArrowhead=kind,
            endArrowhead=kind,
        )
        for kind in arrowheads
    )
    cases.extend(
        arrow(
            f"arrow-{kind}",
            startArrowhead=kind,
            endArrowhead=kind,
        )
        for kind in arrowheads
    )

    for index, element in enumerate(cases):
        board = create(client, f"risky scene {index}")
        response = client.put(
            f"/board/api/boards/{board['id']}/human",
            json={"version": 1, "elements": [element]},
        )
        document = client.get(f"/board/api/boards/{board['id']}/document").json()
        if response.status_code >= 400:
            assert 400 <= response.status_code < 500, response.text
            assert document["version"] == 1
            continue
        assert response.status_code == 200, response.text
        assert document["elements"] == response.json()["elements"]
        svg, _, _ = render.internal_svg(document["elements"])
        for committed in document["elements"]:
            _assert_visual_present(committed, svg)


def test_renderer_unsafe_numbers_are_rejected_without_commit(client):
    for field, value, expected in (
        ("x", 1e307, (413, "board_too_large")),
        ("angle", 1e307, (422, "invalid_scene")),
    ):
        board = create(client, f"unsafe {field}")
        response = client.put(
            f"/board/api/boards/{board['id']}/human",
            json={"version": 1, "elements": [rectangle(**{field: value})]},
        )
        assert (response.status_code, response.json()["code"]) == expected
        assert (
            client.get(f"/board/api/boards/{board['id']}/document").json()["version"]
            == 1
        )


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("seed", 10**400),
        ("roundness", {"type": 10**400}),
        ("fontFamily", 10**400),
    ),
)
def test_huge_integer_is_rejected_at_parse_seam_without_commit(client, field, value):
    board = create(client, f"huge {field}")
    element = (
        text(**{field: value}) if field == "fontFamily" else rectangle(**{field: value})
    )
    response = client.put(
        f"/board/api/boards/{board['id']}/human",
        content=json.dumps({"version": 1, "elements": [element]}),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "invalid_number"
    assert (
        client.get(f"/board/api/boards/{board['id']}/document").json()["version"] == 1
    )


def test_integer_beyond_python_conversion_limit_is_still_a_stable_4xx(client):
    response = client.post(
        "/board/api/boards",
        content='{"title":"huge","extra":' + "1" * 5000 + "}",
        headers={"content-type": "application/json"},
    )
    assert (response.status_code, response.json()["code"]) == (422, "invalid_number")


@pytest.mark.parametrize("constant", ("NaN", "Infinity", "-Infinity", "1e400"))
def test_non_finite_json_number_is_rejected_by_every_mutation_parse_seam(
    client, constant
):
    create_response = client.post(
        "/board/api/boards",
        content=f'{{"title":"bad number","extra":{constant}}}',
        headers={"content-type": "application/json"},
    )
    assert (create_response.status_code, create_response.json()["code"]) == (
        422,
        "invalid_number",
    )

    board = create(client, f"non-finite {constant}")
    save_response = client.put(
        f"/board/api/boards/{board['id']}/human",
        content=f'{{"version":1,"elements":[],"extra":{constant}}}',
        headers={"content-type": "application/json"},
    )
    assert (save_response.status_code, save_response.json()["code"]) == (
        422,
        "invalid_number",
    )
    assert (
        client.get(f"/board/api/boards/{board['id']}/document").json()["version"] == 1
    )


def test_human_body_limit_precedes_json_parsing_and_scene_validation(
    client, monkeypatch
):
    validated = False

    def validate_scene(_elements):
        nonlocal validated
        validated = True
        return [], None

    monkeypatch.setattr(storage, "validate_scene", validate_scene)
    board = create(client)
    body = json.dumps(
        {"version": 1, "elements": [{"padding": "x" * (2 * 1024 * 1024)}]},
        separators=(",", ":"),
    )
    response = client.put(
        f"/board/api/boards/{board['id']}/human",
        content=(
            body[index : index + 64 * 1024].encode()
            for index in range(0, len(body), 64 * 1024)
        ),
        headers={"content-type": "application/json"},
    )

    assert (response.status_code, response.json()) == (
        413,
        {"code": "board_too_large", "detail": "human request exceeds the 2 MiB limit."},
    )
    assert validated is False


def test_scene_validates_pressure_points_frames_and_finite_numbers():
    frame = {
        **common("frame", "frame", x=0, y=0, width=500, height=300),
        "name": "group",
    }
    stroke = {
        **common("stroke", "freedraw", x=20, y=20, width=80, height=20),
        "frameId": "frame",
        "points": [[0, 0], [40, 20], [80, 0]],
        "lastCommittedPoint": None,
        "pressures": [0.2, 0.9, 0.4],
        "simulatePressure": False,
    }
    canonical, bounds = validate_scene([frame, stroke])
    assert canonical[1]["pressures"] == [0.2, 0.9, 0.4]
    assert bounds is not None and bounds.width >= 500
    with pytest.raises(BoardError, match="finite"):
        validate_scene([rectangle(x=float("nan"))])
    with pytest.raises(BoardError, match="valid Unicode"):
        validate_scene([text(value="\ud800")])
    with pytest.raises(BoardError, match="safe color"):
        validate_scene([rectangle(strokeColor="#12345")])


def test_reserved_region_overlap_rejects_without_commit(client):
    board = create(client)
    with storage._connection() as db:
        db.execute(
            "UPDATE boards SET layout_json = ? WHERE id = ?",
            (
                json.dumps(
                    {
                        "anchor": {"x": 0, "y": 0},
                        "items": [],
                        "bounds": {
                            "min_x": 100,
                            "min_y": 100,
                            "max_x": 300,
                            "max_y": 300,
                        },
                    }
                ),
                board["id"],
            ),
        )
        db.commit()
    response = client.put(
        f"/board/api/boards/{board['id']}/human",
        json={"version": 1, "elements": [rectangle(x=150, y=150)]},
    )
    assert (response.status_code, response.json()["code"]) == (
        409,
        "scene_overlaps_agent_layer",
    )
    assert (
        client.get(f"/board/api/boards/{board['id']}/document").json()["version"] == 1
    )


def test_two_connection_stale_save_commits_exactly_once(client):
    board = create(client)

    def save(identifier):
        try:
            return storage.save_human(
                board["id"], 1, [rectangle(identifier)], Author("local")
            )
        except BoardError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ("first", "second")))
    successes = [result for result in results if isinstance(result, dict)]
    failures = [result for result in results if isinstance(result, BoardError)]
    assert len(successes) == len(failures) == 1
    assert (successes[0]["version"], failures[0].body["code"]) == (2, "stale_version")
    with storage._connection() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM board_events WHERE board_id = ?", (board["id"],)
            ).fetchone()[0]
            == 2
        )
        assert (
            db.execute(
                "SELECT version FROM boards WHERE id = ?", (board["id"],)
            ).fetchone()[0]
            == 2
        )


def test_internal_svg_escapes_hostile_text_and_raster_failures_are_stable(monkeypatch):
    element = text(value='</text><script>alert("x")</script>')
    svg, width, height = render.internal_svg([element])
    assert "<script>" not in svg
    assert "&lt;/text&gt;&lt;script&gt;" in svg
    assert 1 <= width <= 2048 and 1 <= height <= 2048
    control = text(value="valid\x00saved")
    control_svg, _, _ = render.internal_svg([control])
    assert "\x00" not in control_svg and "\ufffd" in control_svg
    assert render.image_warnings([control])[0]["code_points"] == ["U+0000"]

    monkeypatch.setattr(render.shutil, "which", lambda _: None)
    with pytest.raises(BoardError) as error:
        render.render_png([element])
    assert (error.value.status, error.value.body["code"]) == (503, "render_unavailable")


def test_raster_timeout_and_output_caps_fail_closed(monkeypatch):
    class TimeoutProcess:
        returncode = None

        def __init__(self, *args, **kwargs):
            self.calls = 0

        def communicate(self, payload=None, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise render.subprocess.TimeoutExpired("bun", timeout)

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(render.shutil, "which", lambda _: "/usr/bin/bun")
    monkeypatch.setattr(render.subprocess, "Popen", TimeoutProcess)
    with pytest.raises(BoardError) as timeout:
        render.render_png([rectangle()])
    assert timeout.value.body["code"] == "render_unavailable"

    class LoudProcess:
        returncode = 0

        def __init__(self, *args, **kwargs):
            self.stdout = kwargs["stdout"]
            self.stderr = kwargs["stderr"]

        def communicate(self, payload=None, timeout=None):
            self.stdout.write(b"x" * (6 * 1024 * 1024 + 1))
            self.stderr.write(b'{"warnings":[]}')

    monkeypatch.setattr(render.subprocess, "Popen", LoudProcess)
    with pytest.raises(BoardError) as loud:
        render.render_png([rectangle()])
    assert loud.value.body["code"] == "render_unavailable"


def test_font_assets_verify_and_corruption_fails_closed(tmp_path, monkeypatch):
    original = render._assets()
    copied = tmp_path / "fonts"
    shutil.copytree(original, copied)
    monkeypatch.setattr(render, "_assets", lambda: copied)
    render.font_manifest.cache_clear()
    assert render.font_manifest()["family_name"] == "Noto Sans"
    font = copied / "NotoSans-Regular-v2.015.ttf"
    font.write_bytes(font.read_bytes()[:-1] + b"x")
    render.font_manifest.cache_clear()
    with pytest.raises(RuntimeError, match="verification"):
        render.font_manifest()
    render.font_manifest.cache_clear()


def test_manifest_discovers_real_board_package():
    boards = [manifest for manifest in discover(ROOT) if manifest.name == "board"]
    assert len(boards) == 1
    assert (boards[0].route, boards[0].port, boards[0].public) == (
        "/board",
        8106,
        False,
    )
