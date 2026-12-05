import json
import math
import shutil
import sqlite3
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core.manifest import discover
from nm_svc_board import render, storage
from nm_svc_board.app import app
from nm_svc_board.identity import is_reserved_agent_id
from nm_svc_board.model import Author, BoardError
from nm_svc_board.scene import PADDING, element_bounds, scene_bounds, validate_scene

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
        "fillStyle": "solid",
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
        "fontFamily": 5,
        "text": value,
        "textAlign": "left",
        "verticalAlign": "top",
        "containerId": None,
        "originalText": value,
        "autoResize": True,
        "lineHeight": 1.25,
        **overrides,
    }


def frame(identifier="frame", **overrides):
    return {
        **common(identifier, "frame"),
        "strokeColor": "#bbb",
        "strokeWidth": 2,
        "roughness": 0,
        "name": "frame",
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

    empty_png = client.get(board["image"]["url"])
    assert empty_png.status_code == 200, empty_png.text
    assert empty_png.content.startswith(b"\x89PNG\r\n\x1a\n")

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
    assert png.headers["etag"] == '"board-2-png-v1"'
    assert png.headers["x-content-type-options"] == "nosniff"
    assert png.content.startswith(b"\x89PNG\r\n\x1a\n")
    stale = client.get(f"/board/api/boards/{board['id']}/render.png?version=1")
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_version")

    supported = create(client, "supported text")
    supported_save = client.put(
        f"/board/api/boards/{supported['id']}/human",
        json={"version": 1, "elements": [text(value="supported\ntext")]},
    )
    assert supported_save.status_code == 200, supported_save.text
    assert supported_save.json()["image"]["warnings"] == []
    supported_png = client.get(supported_save.json()["image"]["url"])
    assert supported_png.status_code == 200, supported_png.text
    _assert_paint_in_element(supported_png.content, text(value="supported\ntext"))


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


def _decoded_png(png):
    width, height, bit_depth, color_type = struct.unpack(">IIBB", png[16:26])
    assert (bit_depth, color_type) == (8, 6)
    offset = 8
    compressed = bytearray()
    while offset < len(png):
        size = struct.unpack(">I", png[offset : offset + 4])[0]
        if png[offset + 4 : offset + 8] == b"IDAT":
            compressed.extend(png[offset + 8 : offset + 8 + size])
        offset += size + 12
    encoded = zlib.decompress(compressed)
    stride = width * 4
    previous = bytearray(stride)
    rows = []
    for row_index in range(height):
        start = row_index * (stride + 1)
        filter_kind = encoded[start]
        row = bytearray(encoded[start + 1 : start + stride + 1])
        for index, value in enumerate(row):
            left = row[index - 4] if index >= 4 else 0
            above = previous[index]
            upper_left = previous[index - 4] if index >= 4 else 0
            if filter_kind == 1:
                row[index] = (value + left) & 255
            elif filter_kind == 2:
                row[index] = (value + above) & 255
            elif filter_kind == 3:
                row[index] = (value + (left + above) // 2) & 255
            elif filter_kind == 4:
                estimate = left + above - upper_left
                choices = (left, above, upper_left)
                row[index] = (
                    value + min(choices, key=lambda item: abs(estimate - item))
                ) & 255
            else:
                assert filter_kind == 0
        rows.append(row)
        previous = row
    return width, height, rows


def _element_pixel_region(png, element, *, elements=None, scale=None):
    width, height, rows = _decoded_png(png)
    bounds = element_bounds(element)
    origin = scene_bounds(elements or [element])
    assert origin is not None
    if scale is None:
        scale = render._render_scale(elements or [element], None)
    left = max(0, math.floor((PADDING + bounds.min_x - origin.min_x) * scale))
    top = max(0, math.floor((PADDING + bounds.min_y - origin.min_y) * scale))
    right = min(width, math.ceil((PADDING + bounds.max_x - origin.min_x) * scale) + 1)
    bottom = min(height, math.ceil((PADDING + bounds.max_y - origin.min_y) * scale) + 1)
    return rows, left, top, right, bottom


def _assert_paint_in_element(png, element, *, elements=None, scale=None):
    rows, left, top, right, bottom = _element_pixel_region(
        png, element, elements=elements, scale=scale
    )
    assert any(
        rows[y][x * 4 : x * 4 + 3] != b"\xff\xff\xff" and rows[y][x * 4 + 3]
        for y in range(top, bottom)
        for x in range(left, right)
    ), element["id"]


def _save_scene_png(client, elements):
    board = create(client, f"parity {elements[0]['id']}")
    response = client.put(
        f"/board/api/boards/{board['id']}/human",
        json={"version": 1, "elements": elements},
    )
    assert response.status_code == 200, response.text
    document = client.get(f"/board/api/boards/{board['id']}/document").json()
    assert document["elements"] == elements
    png = client.get(response.json()["image"]["url"])
    assert png.status_code == 200, png.text
    return png.content


def _save_scene_and_render(client, elements):
    png = _save_scene_png(client, elements)
    for element in elements:
        _assert_paint_in_element(png, element, elements=elements)


def _save_and_render(client, element):
    _save_scene_and_render(client, [element])


def _reject_scene_without_advance(client, elements):
    board = create(client, f"reject {elements[0]['id']}")
    response = client.put(
        f"/board/api/boards/{board['id']}/human",
        json={"version": 1, "elements": elements},
    )
    assert 400 <= response.status_code < 500, response.text
    assert (
        client.get(f"/board/api/boards/{board['id']}/document").json()["version"] == 1
    )


def _reject_without_advance(client, element):
    _reject_scene_without_advance(client, [element])


def test_generated_canonical_subset_has_authoritative_png_paint(client):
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
        rectangle("rectangle"),
        {**common("ellipse", "ellipse")},
        {**common("diamond", "diamond"), "roundness": {"type": 2}},
        frame(),
        text("text", "edge text", fontSize=1),
        line("line"),
        arrow("arrow"),
        freedraw("freedraw-simulated"),
        freedraw("freedraw-pressure", pressures=[0.01, 1], simulatePressure=False),
    ]
    cases.extend(
        [
            rectangle("x-min", x=-4096),
            rectangle("x-max", x=4096),
            rectangle("y-min", y=-4096),
            rectangle("y-max", y=4096),
            rectangle("angle-min", angle=-math.tau),
            rectangle("angle-max", angle=math.tau),
            rectangle("width-min", width=0),
            rectangle("width-max", width=3999),
            rectangle("height-min", height=0),
            rectangle("height-max", height=3999),
            rectangle("seed-min", seed=0),
            rectangle("seed-max", seed=2**31 - 1),
            line("point-x-min", x=4096, points=[[-4096, 0], [-4095, 1]]),
            line("point-x-max", x=-4096, points=[[4095, 0], [4096, 1]]),
            line("point-y-min", y=4096, points=[[0, -4096], [1, -4095]]),
            line("point-y-max", y=-4096, points=[[0, 4095], [1, 4096]]),
            line("committed-min", lastCommittedPoint=[-4096, -4096]),
            line("committed-max", lastCommittedPoint=[4096, 4096]),
            freedraw(
                "pressure-min",
                pressures=[float.fromhex("0x1.0p-1022"), 1],
                simulatePressure=False,
            ),
            text("font-size-max", "x", fontSize=512, width=400, height=640),
            rectangle("round-rectangle", roundness={"type": 3}),
            line("round-line", roundness={"type": 2}),
            arrow("round-arrow", roundness={"type": 2}),
            rectangle("locked", locked=True),
            line("elbowed", elbowed=True),
            text("manual-size", "manual", autoResize=False),
        ]
    )
    cases.extend(
        rectangle(f"stroke-color-{index}", strokeColor=value)
        for index, value in enumerate(
            ("#123", "#1231", "#123f", "#112233", "#11223301", "#112233ff")
        )
    )
    cases.extend(
        rectangle(f"background-color-{index}", backgroundColor=value)
        for index, value in enumerate(
            ("transparent", "#123", "#1230", "#112233", "#11223300")
        )
    )
    cases.extend(rectangle(f"stroke-{value}", strokeWidth=value) for value in (1, 2, 4))
    cases.extend(
        rectangle(f"roughness-{value}", roughness=value) for value in (0, 1, 2)
    )
    cases.extend(
        rectangle(f"opacity-{value}", opacity=value) for value in range(10, 101, 10)
    )
    cases.extend(
        rectangle(f"fill-{value}", fillStyle=value)
        for value in ("hachure", "cross-hatch", "solid", "zigzag")
    )
    cases.extend(
        rectangle(f"stroke-style-{value}", strokeStyle=value)
        for value in ("solid", "dashed", "dotted")
    )
    cases.extend(
        text(f"font-{value}", "font", fontFamily=value, lineHeight=line_height)
        for value, line_height in ((5, 1.25), (6, 1.35), (8, 1.15))
    )
    cases.extend(
        text(f"horizontal-{value}", "align", textAlign=value)
        for value in ("left", "center", "right")
    )
    cases.extend(
        text(f"vertical-{value}", "align", verticalAlign=value)
        for value in ("top", "middle", "bottom")
    )
    cases.extend(
        line(f"line-{kind}", startArrowhead=kind, endArrowhead=kind)
        for kind in arrowheads
    )
    cases.extend(
        arrow(f"arrow-{kind}", startArrowhead=kind, endArrowhead=kind)
        for kind in arrowheads
    )
    for element in cases:
        _save_and_render(client, element)

    canvas_equivalent_strokes = (
        "transparent",
        "#0000",
        "#00000000",
        "#fff",
        "#ffffff",
        "#fff0",
        "#ffffff00",
        "#fff1",
        "#ffffff01",
    )
    for index, stroke_color in enumerate(canvas_equivalent_strokes):
        element = rectangle(
            f"white-on-white-{index}",
            strokeColor=stroke_color,
            strokeWidth=4,
            roughness=0,
        )
        png = _save_scene_png(client, [element])
        rows, left, top, right, bottom = _element_pixel_region(png, element)
        assert all(
            rows[y][x * 4 : x * 4 + 3] == b"\xff\xff\xff"
            for y in range(top, bottom)
            for x in range(left, right)
        ), stroke_color

    dark_fill_strokes = {
        "transparent": None,
        "#0000": None,
        "#00000000": None,
        "#fff": b"\xff\xff\xff",
        "#ffffff": b"\xff\xff\xff",
        "#fff0": None,
        "#ffffff00": None,
        "#fff1": b"\x31\x31\x31",
        "#ffffff01": b"\x23\x23\x23",
    }
    for index, (stroke_color, expected_stroke) in enumerate(dark_fill_strokes.items()):
        element = rectangle(
            f"white-on-dark-{index}",
            strokeColor=stroke_color,
            backgroundColor="#222",
            strokeWidth=4,
            roughness=0,
        )
        png = _save_scene_png(client, [element])
        rows, left, top, right, _ = _element_pixel_region(png, element)
        top_stroke_colors = {
            bytes(rows[y][x * 4 : x * 4 + 3])
            for y in range(top, top + 10)
            for x in range(left + 10, right - 10)
        }
        if expected_stroke is None:
            assert top_stroke_colors == {b"\x22\x22\x22"}, stroke_color
        else:
            assert top_stroke_colors == {
                b"\x22\x22\x22",
                expected_stroke,
            }, stroke_color

    for label, binding in (
        ("focus-min", {"elementId": "target", "focus": -1, "gap": 1}),
        ("focus-max", {"elementId": "target", "focus": 1, "gap": 1}),
        ("gap-min", {"elementId": "target", "focus": 0, "gap": 0}),
        ("gap-max", {"elementId": "target", "focus": 0, "gap": 4096}),
        (
            "fixed-min",
            {"elementId": "target", "focus": 0, "gap": 1, "fixedPoint": [0, 0]},
        ),
        (
            "fixed-max",
            {"elementId": "target", "focus": 0, "gap": 1, "fixedPoint": [1, 1]},
        ),
    ):
        connector = arrow(label, startBinding=binding)
        target = rectangle(
            "target", x=150, boundElements=[{"id": label, "type": "arrow"}]
        )
        _save_scene_and_render(client, [target, connector])


def test_noncanonical_values_reject_without_version_advance(client):
    rejected = [
        rectangle("zero-width", strokeWidth=0),
        rectangle("zero-opacity", opacity=0),
        text("empty-text", ""),
        text("blank-text", "   "),
        text("carriage-return", "a\rb"),
        text("tab", "a\tb"),
        text("empty-original", "visible", originalText=""),
        text("carriage-original", "visible", originalText="a\rb"),
        rectangle("opacity-step", opacity=11),
        rectangle("opacity-above", opacity=110),
        rectangle("roughness", roughness=3),
        text("font", fontFamily=1),
        text("line-height", lineHeight=1.3),
        rectangle("x-below", x=-4097),
        rectangle("x-above", x=4097),
        rectangle("y-below", y=-4097),
        rectangle("y-above", y=4097),
        rectangle("angle-below", angle=math.nextafter(-math.tau, -math.inf)),
        rectangle("angle-above", angle=math.nextafter(math.tau, math.inf)),
        rectangle("width-below", width=-math.ulp(1.0)),
        rectangle("width-above", width=4000),
        rectangle("height-below", height=-math.ulp(1.0)),
        rectangle("height-above", height=4000),
        rectangle("seed-below", seed=-1),
        rectangle("seed-above", seed=2**31),
        text("font-size-below", "x", fontSize=math.nextafter(1, -math.inf)),
        text("font-size-above", "x", fontSize=math.nextafter(512, math.inf)),
        line("point-x-below", x=4096, points=[[-4097, 0], [-4096, 1]]),
        line("point-x-above", x=-4096, points=[[4096, 0], [4097, 1]]),
        line("point-y-below", y=4096, points=[[0, -4097], [1, -4096]]),
        line("point-y-above", y=-4096, points=[[0, 4096], [1, 4097]]),
        line("committed-below", lastCommittedPoint=[-4097, 0]),
        line("committed-above", lastCommittedPoint=[4097, 0]),
        line("line-one", points=[[0, 0]]),
        arrow("arrow-one", points=[[0, 0]], endArrowhead=None),
        freedraw("freedraw-one", points=[[0, 0]]),
        line("line-same", points=[[0, 0], [0, 0]]),
        freedraw("pressure-empty", pressures=[], simulatePressure=False),
        freedraw("pressure-zero", pressures=[0, 0.5], simulatePressure=False),
        freedraw(
            "pressure-above",
            pressures=[math.nextafter(1, math.inf), 0.5],
            simulatePressure=False,
        ),
        freedraw("pressure-simulated", pressures=[0.5, 0.5], simulatePressure=True),
        rectangle("coordinate", x=4097),
    ]
    for element in rejected:
        _reject_without_advance(client, element)

    invalid_bindings = (
        {"elementId": "target", "focus": math.nextafter(-1, -math.inf), "gap": 1},
        {"elementId": "target", "focus": math.nextafter(1, math.inf), "gap": 1},
        {"elementId": "target", "focus": 0, "gap": -math.ulp(1.0)},
        {"elementId": "target", "focus": 0, "gap": math.nextafter(4096, math.inf)},
        {
            "elementId": "target",
            "focus": 0,
            "gap": 1,
            "fixedPoint": [math.nextafter(0, -math.inf), 0],
        },
        {
            "elementId": "target",
            "focus": 0,
            "gap": 1,
            "fixedPoint": [math.nextafter(1, math.inf), 1],
        },
    )
    for index, binding in enumerate(invalid_bindings):
        identifier = f"bad-binding-{index}"
        target = rectangle(
            "target", boundElements=[{"id": identifier, "type": "arrow"}]
        )
        _reject_scene_without_advance(
            client, [target, arrow(identifier, startBinding=binding)]
        )


def test_production_scales_and_representative_maximum_output():
    element = rectangle("scale", width=900, height=900, backgroundColor="#e9ecef")
    for scale in (0.5, 1, 2):
        png, warnings = render.render_png([element], scale=scale)
        width, height = struct.unpack(">II", png[16:24])
        assert (width, height) == (math.ceil(996 * scale), math.ceil(996 * scale))
        assert warnings == []
        _assert_paint_in_element(png, element, scale=scale)
    maximum = rectangle("maximum", width=924, height=924, backgroundColor="#e9ecef")
    png, _ = render.render_png([maximum], scale=2)
    width, height = struct.unpack(">II", png[16:24])
    assert 2040 <= width <= 2048 and 2040 <= height <= 2048
    assert width * height <= 4_194_304 and len(png) <= 5 * 1024 * 1024


def test_bounds_bindings_groups_frames_and_z_order_render_together(client):
    target = rectangle(
        "target",
        x=20,
        y=20,
        backgroundColor="#ff8787",
        groupIds=["group"],
        frameId="frame",
        boundElements=[
            {"id": "label", "type": "text"},
            {"id": "connector", "type": "arrow"},
        ],
    )
    label = text("label", "bound", x=35, y=35, containerId="target", frameId="frame")
    destination = {
        **common("destination", "ellipse", x=260, y=30),
        "frameId": "frame",
        "boundElements": [{"id": "connector", "type": "arrow"}],
    }
    connector = arrow(
        "connector",
        x=120,
        y=60,
        width=140,
        height=10,
        points=[[0, 0], [140, 10]],
        frameId="frame",
        startBinding={"elementId": "target", "focus": 0, "gap": 1},
        endBinding={"elementId": "destination", "focus": 0, "gap": 1},
    )
    front = rectangle(
        "front",
        x=60,
        y=50,
        backgroundColor="#74c0fc",
        groupIds=["group"],
        frameId="frame",
    )
    container = frame("frame", x=0, y=0, width=420, height=180)
    scene = [target, label, destination, connector, front, container]
    board = create(client, "combined parity")
    saved = client.put(
        f"/board/api/boards/{board['id']}/human", json={"version": 1, "elements": scene}
    )
    assert saved.status_code == 200, saved.text
    png = client.get(saved.json()["image"]["url"])
    assert png.status_code == 200
    for element in scene:
        _assert_paint_in_element(png.content, element, elements=scene)


def test_deeply_nested_integer_beyond_python_conversion_limit_is_stable_4xx(client):
    response = client.post(
        "/board/api/boards",
        content='{"title":"huge","extra":{"nested":[{"value":' + "1" * 5000 + "}]}}",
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
    container = frame("frame", x=0, y=0, width=500, height=300, name="group")
    stroke = {
        **common("stroke", "freedraw", x=20, y=20, width=80, height=20),
        "frameId": "frame",
        "points": [[0, 0], [40, 20], [80, 0]],
        "lastCommittedPoint": None,
        "pressures": [0.2, 0.9, 0.4],
        "simulatePressure": False,
    }
    canonical, bounds = validate_scene([container, stroke])
    assert canonical[1]["pressures"] == [0.2, 0.9, 0.4]
    assert bounds is not None and bounds.width >= 500
    with pytest.raises(BoardError, match="finite"):
        validate_scene([rectangle(x=float("nan"))])
    with pytest.raises(BoardError, match="valid Unicode"):
        validate_scene([text(value="\ud800")])
    with pytest.raises(BoardError, match="safe color"):
        validate_scene([rectangle(strokeColor="#12345")])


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


def test_hostile_text_renders_inert_and_raster_failures_are_stable(monkeypatch):
    element = text(value='</text><script>alert("x")</script>&xxe;')
    png, warnings = render.render_png([element])
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert warnings == []
    control = text(value="valid\x00saved")
    expected_warning = render.image_warnings([control])
    assert expected_warning[0]["code_points"] == ["U+0000"]
    control_png, actual_warning = render.render_png([control])
    assert control_png.startswith(b"\x89PNG\r\n\x1a\n")
    assert actual_warning == expected_warning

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


def test_semantic_codec_canonical_escaping_locations_references_and_limits():
    from nm_svc_board.semantic import emit, parse, quote

    values = {
        "newline": "line\nnext",
        "quote": 'say "yes"',
        "slash": "a\\b",
        "controls": "\x00\b\f\r\t",
        "bidi": "\u202eleft\u2066",
        "keyword": "node format connect",
        "multibyte": "é雪",
        "separator": "line\u2028separator",
    }
    for value in values.values():
        assert "\n" not in quote(value)
        document = parse(f"format board/v1\ntext note {quote(value)} in root\n")
        assert document["items"][0]["text"] == value
        assert parse(emit(document)) == document
    assert quote(values["controls"]) == '"\\u0000\\b\\f\\r\\t"'
    assert quote(values["bidi"]) == '"\\u202Eleft\\u2066"'

    with pytest.raises(BoardError) as error:
        parse(
            'format board/v1\ntext ok "é" in root\nnode bad "x" shape box in missing\n'
        )
    assert error.value.body == {
        "code": "invalid_structure",
        "detail": "unknown parent missing",
        "location": {"line": 3, "column": 1, "byte_offset": 37},
    }
    invalid = [
        'node n "x" shape box in root x 1',
        'node n "x" shape nope in root',
        "connect c n -> n",
        'text N "x" in root',
    ]
    for record in invalid:
        with pytest.raises(BoardError) as rejected:
            parse(f"format board/v1\n{record}\n")
        assert rejected.value.body["code"] == "invalid_structure"
        assert "location" in rejected.value.body

    with pytest.raises(BoardError, match="text exceeds"):
        parse(f"format board/v1\ntext note {quote('x' * 501)} in root\n")
    records = "\n".join(f'node n{i} "n" shape box in root' for i in range(200))
    assert len(parse(f"format board/v1\n{records}\n")["items"]) == 200
    with pytest.raises(BoardError, match="count exceeds"):
        parse(f'format board/v1\n{records}\nnode overflow "n" shape box in root\n')
    limit_documents = {
        "text": [f'text t{i} "t" in root' for i in range(101)],
        "container": [f'container c{i} "c" direction right in root' for i in range(31)],
        "group": ['node a "a" shape box in root', 'node b "b" shape box in root']
        + [f'group g{i} "g" members a,b' for i in range(51)],
        "connection": ['node a "a" shape box in root', 'node b "b" shape box in root']
        + [f"connect e{i} a -> b" for i in range(301)],
    }
    for lines in limit_documents.values():
        with pytest.raises(BoardError, match="count exceeds"):
            parse("format board/v1\n" + "\n".join(lines) + "\n")
    maximum = (
        [f'node n{i} "n" shape box in root' for i in range(200)]
        + [f'text t{i} "t" in root' for i in range(100)]
        + [f'container c{i} "c" direction right in root' for i in range(30)]
        + [f'group g{i} "g" members n0,n1' for i in range(50)]
        + [f"connect e{i} n0 -> n1" for i in range(120)]
    )
    assert len(parse("format board/v1\n" + "\n".join(maximum) + "\n")["items"]) == 500
    with pytest.raises(BoardError, match="count exceeds"):
        parse(
            "format board/v1\n" + "\n".join(maximum) + "\nconnect overflow n0 -> n1\n"
        )
    with pytest.raises(BoardError) as too_large:
        parse("format board/v1\n#" + "x" * (256 * 1024))
    assert (too_large.value.status, too_large.value.body["code"]) == (
        413,
        "board_too_large",
    )


def _public_board_state(client, board_id):
    return (
        client.get(f"/board/api/boards/{board_id}/document").json(),
        client.get(f"/board/api/boards/{board_id}/history").json(),
    )


def test_duplicate_json_keys_reject_before_every_mutation_and_leave_state_unchanged(
    client,
):
    board = create(client)
    board_id = board["id"]
    unchanged = _public_board_state(client, board_id)

    duplicate_handoff = client.post(
        f"/board/api/boards/{board_id}/handoff",
        content='{"version":1,"version":1}',
        headers={"Content-Type": "application/json"},
    )
    assert (duplicate_handoff.status_code, duplicate_handoff.json()["code"]) == (
        422,
        "invalid_request",
    )
    assert _public_board_state(client, board_id) == unchanged

    duplicate_scene = json.dumps(rectangle()).replace(
        '"id": "shape"', '"id":"other","id":"shape"', 1
    )
    duplicate_save = client.put(
        f"/board/api/boards/{board_id}/human",
        content=f'{{"version":1,"elements":[{duplicate_scene}]}}',
        headers={"Content-Type": "application/json"},
    )
    assert (duplicate_save.status_code, duplicate_save.json()["code"]) == (
        422,
        "invalid_request",
    )
    assert _public_board_state(client, board_id) == unchanged

    turn_id, claimed = _handoff_claim(client, board)
    active = _public_board_state(client, board_id)
    structure = json.dumps('format board/v1\nnode api "API" shape box in root\n')
    summary = json.dumps("duplicate boundary")
    version = claimed["version"]
    apply_bodies = [
        f'{{"version":{version},"version":{version},"turn_id":"{turn_id}","structure_text":{structure},"summary":{summary}}}',
        f'{{"version":{version},"turn_id":"{turn_id}","turn_id":"{turn_id}","structure_text":{structure},"summary":{summary}}}',
        f'{{"version":{version},"turn_id":"{turn_id}","structure_text":{structure},"structure_text":{structure},"summary":{summary}}}',
        f'{{"version":{version},"turn_id":"{turn_id}","structure_text":{structure},"summary":{summary},"extra":{{"scene":{{"id":"a","id":"b"}}}}}}',
    ]
    for body in apply_bodies:
        rejected = client.put(
            f"/board/api/boards/{board_id}/structure",
            content=body,
            headers={"Content-Type": "application/json", **_agent_headers()},
        )
        assert (rejected.status_code, rejected.json()["code"]) == (
            422,
            "invalid_request",
        )
        assert _public_board_state(client, board_id) == active


def test_semantic_apply_request_cap_is_stable_json(client):
    board = create(client)
    response = client.put(
        f"/board/api/boards/{board['id']}/structure",
        content=b"{" + b" " * (2 * 1024 * 1024),
        headers={"Content-Type": "application/json"},
    )
    assert (response.status_code, response.json()["code"]) == (413, "board_too_large")


def _agent_headers(name="zeta-board"):
    return {"X-Neenmachine-Author": name}


def _handoff_claim(client, board):
    handed = client.post(
        f"/board/api/boards/{board['id']}/handoff", json={"version": board["version"]}
    )
    assert handed.status_code == 200, handed.text
    turn_id = handed.json()["turn"]["turn_id"]
    claimed = client.post(
        f"/board/api/boards/{board['id']}/turns/{turn_id}/claim",
        json={"version": handed.json()["version"]},
        headers=_agent_headers(),
    )
    assert claimed.status_code == 200, claimed.text
    return turn_id, claimed.json()


def _apply(
    client,
    board_id,
    turn_id,
    version,
    text='format board/v1\nnode api "API" shape box in root\n',
):
    return client.put(
        f"/board/api/boards/{board_id}/structure",
        headers=_agent_headers(),
        json={
            "version": version,
            "turn_id": turn_id,
            "structure_text": text,
            "summary": "added API",
        },
    )


def test_compiled_semantic_identity_is_board_scoped_locked_and_reserved_from_humans(
    client,
):
    board = create(client)
    turn_id, claimed = _handoff_claim(client, board)
    applied = _apply(client, board["id"], turn_id, claimed["version"])
    assert applied.status_code == 200, applied.text

    compiled = storage.render_source(board["id"], applied.json()["version"])
    assert len(compiled) == 2
    assert all(element["locked"] for element in compiled)
    assert all(is_reserved_agent_id(element["id"]) for element in compiled)
    assert {element["customData"]["board"]["semanticId"] for element in compiled} == {
        "api"
    }
    assert {element["customData"]["board"]["role"] for element in compiled} == {
        "node",
        "node-label",
    }
    other = create(client, "same semantic ids")
    other_turn_id, other_claimed = _handoff_claim(client, other)
    other_applied = _apply(client, other["id"], other_turn_id, other_claimed["version"])
    assert other_applied.status_code == 200, other_applied.text
    other_compiled = storage.render_source(other["id"], other_applied.json()["version"])
    assert {element["id"] for element in compiled}.isdisjoint(
        element["id"] for element in other_compiled
    )

    finished = client.post(
        f"/board/api/boards/{board['id']}/turns/{turn_id}/finish",
        json={"version": applied.json()["version"], "summary": "done"},
        headers=_agent_headers(),
    )
    assert finished.status_code == 200, finished.text
    unchanged = _public_board_state(client, board["id"])
    collision = client.put(
        f"/board/api/boards/{board['id']}/human",
        json={
            "version": finished.json()["version"],
            "elements": [rectangle(compiled[0]["id"])],
        },
    )
    assert (collision.status_code, collision.json()["code"]) == (422, "invalid_scene")
    assert "reserved agent namespace" in collision.json()["detail"]
    assert _public_board_state(client, board["id"]) == unchanged


def test_agent_turn_apply_finish_exact_base_undo_and_local_placement(client):
    board = create(client)
    human = client.put(
        f"/board/api/boards/{board['id']}/human",
        json={"version": 1, "elements": [rectangle(x=-17, y=19, width=101, height=60)]},
    ).json()
    turn_id, claimed = _handoff_claim(client, human)
    applied = _apply(client, board["id"], turn_id, claimed["version"])
    assert applied.status_code == 200, applied.text
    value = applied.json()
    assert (
        value["structure_text"] == 'format board/v1\nnode api "API" shape box in root\n'
    )
    assert value["layout"]["bounds"]["min_y"] >= 19 + 60 + 48
    semantic_png = client.get(value["image"]["url"])
    assert semantic_png.status_code == 200, semantic_png.text
    assert semantic_png.content.startswith(b"\x89PNG\r\n\x1a\n")
    first_geometry = value["layout"]["items"]

    resized = _apply(
        client,
        board["id"],
        turn_id,
        value["version"],
        'format board/v1\nnode api "A much longer API label" shape box in root\n',
    )
    assert resized.status_code == 200, resized.text
    assert resized.json()["layout"]["bounds"]["min_y"] >= 19 + 60 + 48
    assert resized.json()["layout"]["items"] != first_geometry

    wrong = client.post(
        f"/board/api/boards/{board['id']}/turns/{turn_id}/finish",
        json={"version": resized.json()["version"], "summary": "done"},
        headers=_agent_headers("other"),
    )
    assert (wrong.status_code, wrong.json()["code"]) == (
        403,
        "turn_owned_by_other_agent",
    )
    finished = client.post(
        f"/board/api/boards/{board['id']}/turns/{turn_id}/finish",
        json={"version": resized.json()["version"], "summary": "done"},
        headers=_agent_headers(),
    )
    assert finished.status_code == 200, finished.text
    assert finished.json()["turn"]["state"] == "human"
    storage.initialize()
    assert (
        client.get(f"/board/api/boards/{board['id']}/document").json()["version"]
        == finished.json()["version"]
    )
    finished_history = client.get(f"/board/api/boards/{board['id']}/history").json()
    assert finished_history["turns"][0]["can_undo"]

    undone = client.post(
        f"/board/api/boards/{board['id']}/turns/{turn_id}/undo",
        json={"version": finished.json()["version"]},
    )
    assert undone.status_code == 200, undone.text
    assert undone.json()["structure"] == {"format": "board/v1", "items": []}
    assert undone.json()["layout"] == {"anchor": None, "items": [], "bounds": None}
    history = client.get(f"/board/api/boards/{board['id']}/history").json()
    assert [item["kind"] for item in history["items"][:3]] == [
        "agent_undone",
        "agent_finished",
        "agent_applied",
    ]
    assert history["turns"][0]["turn_id"] == turn_id
    assert history["turns"][0]["state"] == "undone"
    assert not history["turns"][0]["can_take_back"]
    assert not history["turns"][0]["can_undo"]


def test_turn_recovery_duplicate_stale_newer_work_and_no_partial_apply(
    client, monkeypatch
):
    board = create(client)
    turn_id, claimed = _handoff_claim(client, board)
    before = client.get(f"/board/api/boards/{board['id']}/document").json()
    human_apply = client.put(
        f"/board/api/boards/{board['id']}/structure",
        json={
            "version": claimed["version"],
            "turn_id": turn_id,
            "structure_text": "not parsed",
            "summary": "wrong owner",
        },
    )
    assert (human_apply.status_code, human_apply.json()["code"]) == (
        403,
        "human_cannot_apply",
    )

    def unavailable(*_args):
        raise BoardError(503, "layout_unavailable", "failed safely")

    actual_layout = storage.local_layout
    monkeypatch.setattr(storage, "local_layout", unavailable)
    failed = _apply(client, board["id"], turn_id, claimed["version"])
    assert (failed.status_code, failed.json()["code"]) == (503, "layout_unavailable")
    assert client.get(f"/board/api/boards/{board['id']}/document").json() == before
    monkeypatch.setattr(storage, "local_layout", actual_layout)

    applied = _apply(client, board["id"], turn_id, claimed["version"])
    assert applied.status_code == 200, applied.text
    duplicate = _apply(client, board["id"], turn_id, claimed["version"])
    assert (duplicate.status_code, duplicate.json()["code"]) == (409, "stale_version")
    taken = client.post(
        f"/board/api/boards/{board['id']}/turns/{turn_id}/take-back",
        json={"version": applied.json()["version"]},
    )
    assert taken.status_code == 200, taken.text
    assert taken.json()["structure"]["items"] == []

    second_turn, second_claim = _handoff_claim(client, taken.json())
    second_apply = _apply(
        client, board["id"], second_turn, second_claim["version"]
    ).json()
    finished = client.post(
        f"/board/api/boards/{board['id']}/turns/{second_turn}/finish",
        json={"version": second_apply["version"], "summary": "done"},
        headers=_agent_headers(),
    ).json()
    newer = client.put(
        f"/board/api/boards/{board['id']}/human",
        json={"version": finished["version"], "elements": [rectangle("later", x=-300)]},
    ).json()
    rejected = client.post(
        f"/board/api/boards/{board['id']}/turns/{second_turn}/undo",
        json={"version": newer["version"]},
    )
    assert (rejected.status_code, rejected.json()["code"]) == (409, "undo_unavailable")
    assert (
        client.get(f"/board/api/boards/{board['id']}/document").json()["elements"][0][
            "id"
        ]
        == "later"
    )


def test_history_derives_semantic_review_from_persisted_turn_facts(client):
    board = create(client)
    first_turn, first_claim = _handoff_claim(client, board)
    base_text = (
        "format board/v1\n"
        'node keep "Old" shape box in root\n'
        'node remove "Remove" shape box in root\n'
    )
    base = _apply(
        client, board["id"], first_turn, first_claim["version"], base_text
    ).json()
    baseline = client.post(
        f"/board/api/boards/{board['id']}/turns/{first_turn}/finish",
        json={"version": base["version"], "summary": "baseline"},
        headers=_agent_headers(),
    ).json()

    turn_id, claimed = _handoff_claim(client, baseline)
    first = _apply(
        client,
        board["id"],
        turn_id,
        claimed["version"],
        'format board/v1\nnode add "Added" shape box in root\nnode keep "Changed" shape box in root\n',
    ).json()
    second = _apply(
        client,
        board["id"],
        turn_id,
        first["version"],
        'format board/v1\nnode keep "Changed again" shape box in root\nnode add "Added" shape box in root\n',
    ).json()
    finished = client.post(
        f"/board/api/boards/{board['id']}/turns/{turn_id}/finish",
        json={"version": second["version"], "summary": "final summary"},
        headers=_agent_headers(),
    )
    assert finished.status_code == 200, finished.text

    history = client.get(f"/board/api/boards/{board['id']}/history").json()
    review = history["turns"][0]
    assert {
        "turn_id": review["turn_id"],
        "state": review["state"],
        "agent": review["agent"],
        "summary": review["summary"],
        "apply_count": review["apply_count"],
        "can_undo": review["can_undo"],
    } == {
        "turn_id": turn_id,
        "state": "finished",
        "agent": "zeta-board",
        "summary": "final summary",
        "apply_count": 2,
        "can_undo": True,
    }
    assert review["changes"] == [
        {"id": "add", "status": "added"},
        {"id": "keep", "status": "changed"},
        {"id": "remove", "status": "removed"},
    ]

    newer = client.put(
        f"/board/api/boards/{board['id']}/human",
        json={
            "version": finished.json()["version"],
            "elements": [rectangle("later", x=-300)],
        },
    )
    assert newer.status_code == 200, newer.text
    stale_history = client.get(f"/board/api/boards/{board['id']}/history").json()
    stale_review = stale_history["turns"][0]
    assert stale_review["can_undo"] is False
    assert stale_review["changes"] == [
        {"id": "add", "status": "added"},
        {"id": "keep", "status": "changed"},
        {"id": "remove", "status": "removed"},
    ]
    assert (
        stale_review["undo_unavailable_reason"]
        == "newer work exists; this turn can no longer be undone."
    )
    assert all(
        turn["undo_unavailable_reason"] is None
        for turn in stale_history["turns"][1:]
        if turn["state"] == "finished"
    )


def test_take_back_and_undo_restore_exact_nonempty_structure_layout_and_human_scene(
    client,
):
    board = create(client)
    human = client.put(
        f"/board/api/boards/{board['id']}/human",
        json={"version": board["version"], "elements": [rectangle("human", x=-240)]},
    ).json()
    first_turn, first_claim = _handoff_claim(client, human)
    base = _apply(
        client,
        board["id"],
        first_turn,
        first_claim["version"],
        'format board/v1\nnode base "Non-empty base" shape box in root\n',
    ).json()
    base = client.post(
        f"/board/api/boards/{board['id']}/turns/{first_turn}/finish",
        json={"version": base["version"], "summary": "base"},
        headers=_agent_headers(),
    ).json()
    expected = {
        "structure": base["structure"],
        "layout": base["layout"],
        "elements": base["elements"],
    }
    assert expected["layout"]["anchor"] is not None
    assert expected["layout"]["items"]

    take_turn, take_claim = _handoff_claim(client, base)
    changed = _apply(
        client,
        board["id"],
        take_turn,
        take_claim["version"],
        'format board/v1\nnode changed "Changed" shape box in root\n',
    ).json()
    taken = client.post(
        f"/board/api/boards/{board['id']}/turns/{take_turn}/take-back",
        json={"version": changed["version"]},
    )
    assert taken.status_code == 200, taken.text
    assert {key: taken.json()[key] for key in expected} == expected

    undo_turn, undo_claim = _handoff_claim(client, taken.json())
    changed = _apply(
        client,
        board["id"],
        undo_turn,
        undo_claim["version"],
        'format board/v1\nnode changed "Changed again" shape box in root\n',
    ).json()
    finished = client.post(
        f"/board/api/boards/{board['id']}/turns/{undo_turn}/finish",
        json={"version": changed["version"], "summary": "changed"},
        headers=_agent_headers(),
    ).json()
    undone = client.post(
        f"/board/api/boards/{board['id']}/turns/{undo_turn}/undo",
        json={"version": finished["version"]},
    )
    assert undone.status_code == 200, undone.text
    assert {key: undone.json()[key] for key in expected} == expected


def test_apply_take_back_and_human_save_undo_races_have_one_winner(client):
    board = create(client)
    turn_id, claimed = _handoff_claim(client, board)

    with ThreadPoolExecutor(max_workers=2) as pool:
        apply_response, take_response = list(
            pool.map(
                lambda action: (
                    _apply(client, board["id"], turn_id, claimed["version"])
                    if action == "apply"
                    else client.post(
                        f"/board/api/boards/{board['id']}/turns/{turn_id}/take-back",
                        json={"version": claimed["version"]},
                    )
                ),
                ("apply", "take"),
            )
        )
    assert sorted([apply_response.status_code, take_response.status_code]) == [200, 409]
    assert {
        apply_response.json()["code"]
        if apply_response.status_code == 409
        else take_response.json()["code"]
    } <= {"stale_version", "turn_conflict"}
    with storage._connection() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM board_events WHERE board_id=? AND version=?",
                (board["id"], claimed["version"] + 1),
            ).fetchone()[0]
            == 1
        )

    if take_response.status_code == 200:
        current = take_response.json()
    else:
        applied = apply_response.json()
        current = client.post(
            f"/board/api/boards/{board['id']}/turns/{turn_id}/finish",
            json={"version": applied["version"], "summary": "done"},
            headers=_agent_headers(),
        ).json()
    if current["turn"]["state"] != "human":
        raise AssertionError("race did not leave a recoverable board")
    if not client.get(f"/board/api/boards/{board['id']}/history").json()["turns"][0][
        "can_undo"
    ]:
        next_turn, next_claim = _handoff_claim(client, current)
        applied = _apply(client, board["id"], next_turn, next_claim["version"]).json()
        current = client.post(
            f"/board/api/boards/{board['id']}/turns/{next_turn}/finish",
            json={"version": applied["version"], "summary": "done"},
            headers=_agent_headers(),
        ).json()
        turn_id = next_turn

    with ThreadPoolExecutor(max_workers=2) as pool:
        save_response, undo_response = list(
            pool.map(
                lambda action: (
                    client.put(
                        f"/board/api/boards/{board['id']}/human",
                        json={
                            "version": current["version"],
                            "elements": [rectangle("race")],
                        },
                    )
                    if action == "save"
                    else client.post(
                        f"/board/api/boards/{board['id']}/turns/{turn_id}/undo",
                        json={"version": current["version"]},
                    )
                ),
                ("save", "undo"),
            )
        )
    assert sorted([save_response.status_code, undo_response.status_code]) == [200, 409]
    assert (
        save_response.json()
        if save_response.status_code == 200
        else undo_response.json()
    )["version"] == current["version"] + 1
    with storage._connection() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM board_events WHERE board_id=? AND version=?",
                (board["id"], current["version"] + 1),
            ).fetchone()[0]
            == 1
        )


def test_semantic_overlap_and_extent_reject_without_commit(client, monkeypatch):
    board = create(client)
    turn_id, claimed = _handoff_claim(client, board)
    baseline = client.get(f"/board/api/boards/{board['id']}/document").json()

    def overlap(*_args):
        return {
            "items": [
                {
                    "id": "api",
                    "kind": "node",
                    "x": 0,
                    "y": 0,
                    "width": 100,
                    "height": 60,
                }
            ],
            "bounds": {"min_x": 0, "min_y": 0, "max_x": 5000, "max_y": 60},
        }

    monkeypatch.setattr(storage, "local_layout", overlap)
    rejected = _apply(client, board["id"], turn_id, claimed["version"])
    assert (rejected.status_code, rejected.json()["code"]) == (413, "board_too_large")
    assert client.get(f"/board/api/boards/{board['id']}/document").json() == baseline


def test_concurrent_handoff_claim_and_apply_have_one_atomic_winner(client):
    board = create(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(
                lambda _: client.post(
                    f"/board/api/boards/{board['id']}/handoff", json={"version": 1}
                ),
                range(2),
            )
        )
    assert sorted(response.status_code for response in responses) == [200, 409]
    handed = next(
        response.json() for response in responses if response.status_code == 200
    )
    turn_id = handed["turn"]["turn_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(
            pool.map(
                lambda name: client.post(
                    f"/board/api/boards/{board['id']}/turns/{turn_id}/claim",
                    json={"version": handed["version"]},
                    headers=_agent_headers(name),
                ),
                ("agent-a", "agent-b"),
            )
        )
    assert sorted(response.status_code for response in claims) == [200, 409]
    winner = next(response.json() for response in claims if response.status_code == 200)
    owner = winner["turn"]["agent"]

    def concurrent_apply(label):
        return client.put(
            f"/board/api/boards/{board['id']}/structure",
            headers=_agent_headers(owner),
            json={
                "version": winner["version"],
                "turn_id": turn_id,
                "structure_text": f'format board/v1\nnode api "{label}" shape box in root\n',
                "summary": label,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        applies = list(pool.map(concurrent_apply, ("one", "two")))
    assert sorted(response.status_code for response in applies) == [200, 409]
    current = client.get(f"/board/api/boards/{board['id']}/document").json()
    successful = next(
        response.json() for response in applies if response.status_code == 200
    )
    assert current["version"] == successful["version"]
    assert current["structure"] == successful["structure"]
    with storage._connection() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM board_events WHERE board_id=? AND kind='agent_applied'",
                (board["id"],),
            ).fetchone()[0]
            == 1
        )


def test_every_turn_transition_rolls_back_when_projection_fails(client, monkeypatch):
    human = Author("local", None, "human")
    agent = Author("zeta-board", None, "agent")
    board = create(client)
    actual_record = storage._record

    def fail_projection(*_args, **_kwargs):
        raise RuntimeError("projection cancelled")

    def must_rollback(call):
        before = storage.get_document(board["id"])
        monkeypatch.setattr(storage, "_record", fail_projection)
        with pytest.raises(RuntimeError, match="projection cancelled"):
            call()
        monkeypatch.setattr(storage, "_record", actual_record)
        assert storage.get_document(board["id"]) == before

    must_rollback(lambda: storage.handoff(board["id"], 1, human))
    handed = storage.handoff(board["id"], 1, human)
    turn_id = handed["turn"]["turn_id"]
    must_rollback(lambda: storage.claim(board["id"], turn_id, handed["version"], agent))
    claimed = storage.claim(board["id"], turn_id, handed["version"], agent)
    structure = 'format board/v1\nnode api "API" shape box in root\n'
    must_rollback(
        lambda: storage.apply_structure(
            board["id"], claimed["version"], turn_id, structure, "apply", agent
        )
    )
    applied = storage.apply_structure(
        board["id"], claimed["version"], turn_id, structure, "apply", agent
    )
    must_rollback(
        lambda: storage.take_back(board["id"], turn_id, applied["version"], human)
    )
    must_rollback(
        lambda: storage.finish(
            board["id"], turn_id, applied["version"], "finish", agent
        )
    )
    finished = storage.finish(board["id"], turn_id, applied["version"], "finish", agent)
    must_rollback(
        lambda: storage.undo(board["id"], turn_id, finished["version"], human)
    )


def test_empty_semantic_document_releases_anchor_and_readdition_places_again(client):
    board = create(client)
    turn_id, claimed = _handoff_claim(client, board)
    first = _apply(client, board["id"], turn_id, claimed["version"]).json()
    assert first["layout"]["anchor"] == {"x": 0, "y": 0}
    empty = _apply(
        client, board["id"], turn_id, first["version"], "format board/v1\n"
    ).json()
    assert empty["layout"] == {"anchor": None, "items": [], "bounds": None}
    restored = _apply(client, board["id"], turn_id, empty["version"]).json()
    assert restored["layout"]["anchor"] == {"x": 0, "y": 0}


def test_nm37_saved_v1_nodes_wrap_and_center(client):
    from nm_svc_board.semantic import emit, parse

    board = create(client)
    source = (
        "format board/v1\n"
        'node hi "hello back from zeta" shape box in root\n'
        'node note "your turn again whenever you like" shape ellipse in root\n'
        "connect c1 hi -> note\n"
    )
    structure = parse(source)
    old_layout = {
        "anchor": {"x": 0, "y": 0},
        "bounds": {"min_x": 0, "min_y": 0, "max_x": 3157, "max_y": 72},
        "items": [
            {"id": "hi", "kind": "node", "x": 0, "y": 0, "width": 1172, "height": 72},
            {
                "id": "note",
                "kind": "node",
                "x": 1244,
                "y": 0,
                "width": 1913,
                "height": 72,
            },
            {
                "id": "c1",
                "kind": "connection",
                "x": 1172,
                "y": 36,
                "width": 72,
                "height": 0,
                "points": [[1172, 36], [1244, 36]],
            },
        ],
    }
    with storage._transaction(write=True) as db:
        db.execute(
            "UPDATE boards SET structure_json=?,layout_json=? WHERE id=?",
            (json.dumps(structure), json.dumps(old_layout), board["id"]),
        )
    elements = storage.render_source(board["id"], board["version"])
    shapes = {
        e["customData"]["board"]["semanticId"]: e
        for e in elements
        if e["type"] in {"rectangle", "ellipse"}
    }
    assert max(e["width"] for e in shapes.values()) <= 280, (
        "NM-37: saved nodes must not be wide strips"
    )
    labels = [e for e in elements if e["type"] == "text"]
    assert len(labels) == 2 and any("\n" in e["text"] for e in labels)
    for label in labels:
        shape = shapes[label["customData"]["board"]["semanticId"]]
        for axis, extent, padding in (("x", "width", 12), ("y", "height", 10)):
            assert label[axis] - shape[axis] >= padding
            assert (
                abs(label[axis] + label[extent] / 2 - shape[axis] - shape[extent] / 2)
                <= 1
            )
    document = storage.get_document(board["id"])
    assert emit(document["structure"]) == emit(structure)
    assert (
        client.get(document["image"]["url"]).content == render.render_png(elements)[0]
    )
    with storage._transaction() as db:
        assert (
            json.loads(
                db.execute(
                    "SELECT layout_json FROM boards WHERE id=?", (board["id"],)
                ).fetchone()[0]
            )
            == old_layout
        )


def test_legacy_projection_warns_without_locking_out_human_save_or_agent_repair(client):
    from nm_svc_board.semantic import parse

    board = create(client)
    source = 'format board/v1\nnode bad "one\\ntwo\\nthree\\nfour" shape box in root\n'
    structure = parse(source)
    old_layout = {
        "anchor": {"x": 0, "y": 0},
        "bounds": None,
        "items": [{"id": "bad", "kind": "node"}],
    }
    with storage._transaction(write=True) as db:
        db.execute(
            "UPDATE boards SET structure_json=?,layout_json=? WHERE id=?",
            (json.dumps(structure), json.dumps(old_layout), board["id"]),
        )
    path = f"/board/api/boards/{board['id']}"
    read = client.get(f"{path}/read").json()
    assert read["structure_text"] == source
    warning = next(
        w for w in read["image"]["warnings"] if w["code"] == "legacy_projection_failed"
    )
    assert warning["recovery"] and warning["fix"]
    assert {
        "metric": "label_lines",
        "ids": ["bad"],
        "actual": 4,
        "minimum": 1,
        "maximum": 3,
    } in warning["metrics"]
    image = client.get(read["image"]["url"])
    assert image.status_code == 422 and image.json() == warning
    snapshot = client.get(f"{path}/document").json()
    assert snapshot["version"] == board["version"] and snapshot["layout"]["items"] == []
    assert snapshot["structure"] == structure
    marks = [rectangle("a"), rectangle("b", x=12, y=12)]
    saved = client.put(
        f"{path}/human", json={"version": read["version"], "elements": marks}
    )
    assert saved.status_code == 200 and len(saved.json()["elements"]) == 2
    turn_id, claimed = _handoff_claim(client, saved.json())
    rejected = _apply(client, board["id"], turn_id, claimed["version"], source)
    assert (
        rejected.status_code == 422
        and rejected.json()["code"] == "layout_quality_failed"
    )
    assert rejected.json()["metrics"] == warning["metrics"]
    assert client.get(f"{path}/document").json() == claimed
    repaired = _apply(client, board["id"], turn_id, claimed["version"])
    assert repaired.status_code == 200, repaired.text
    assert "warning" not in repaired.json()["layout"]
    assert client.get(repaired.json()["image"]["url"]).status_code == 200
