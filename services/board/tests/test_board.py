import math
import shutil
import signal
import struct
import subprocess
import threading
import time
import zlib
from pathlib import Path

import nm_core.db
import pytest
from fastapi.testclient import TestClient
from nm_core import runs
from nm_core.manifest import discover
from nm_svc_board import bun, layout, migration, render, storage
from nm_svc_board.app import app
from nm_svc_board.model import BoardError
from nm_svc_board.scene import PADDING, canonical_scene, element_bounds, scene_bounds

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


def test_scene_rejects_tombstones_and_rejects_unknown_external_content_bad_references_and_outliers():
    deleted = {"type": "image", "id": "gone", "isDeleted": True, "fileId": "external"}
    canonical, _ = canonical_scene(
        [
            {
                **rectangle(),
                "version": 1,
                "versionNonce": 2,
                "updated": 3,
                "index": "a0",
            },
        ]
    )
    assert canonical == [rectangle()]
    with pytest.raises(BoardError, match="explicit revision-checked delete"):
        canonical_scene([deleted])
    with pytest.raises(BoardError, match="unknown field link"):
        canonical_scene([{**rectangle(), "link": "https://example.invalid"}])
    with pytest.raises(BoardError, match="bound reference does not resolve"):
        canonical_scene([rectangle(boundElements=[{"id": "missing", "type": "text"}])])
    with pytest.raises(BoardError, match="not bidirectional"):
        canonical_scene(
            [rectangle(boundElements=[{"id": "label", "type": "text"}]), text()]
        )
    with pytest.raises(BoardError) as error:
        canonical_scene([rectangle("origin"), rectangle("outlier", x=-10_000)])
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
    response = client.post(
        f"/board/api/boards/{board['id']}/apply",
        json=batch(elements),
    )
    assert response.status_code == 200, response.text
    document = client.get(f"/board/api/boards/{board['id']}/read").json()
    assert [record["element"]["id"] for record in document["elements"]] == [
        e["id"] for e in elements
    ]
    png = client.get(document["render_url"])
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
    response = client.post(
        f"/board/api/boards/{board['id']}/apply",
        json=batch(elements),
    )
    assert 400 <= response.status_code < 500, response.text
    assert client.get(f"/board/api/boards/{board['id']}/read").json()["revision"] == 0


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
    saved = client.post(f"/board/api/boards/{board['id']}/apply", json=batch(scene))
    assert saved.status_code == 200, saved.text
    png = client.get(f"/board/api/boards/{board['id']}/render.png?revision=1")
    assert png.status_code == 200
    for element in scene:
        _assert_paint_in_element(png.content, element, elements=scene)


def test_move_changes_overlap_pixel_and_revision_contract(client):
    board = create(client, "overlap")
    path = f"{API}/{board['id']}"
    back = rectangle("back", backgroundColor="#ff0000")
    front = rectangle("front", backgroundColor="#0000ff")
    assert client.post(path + "/apply", json=batch([back, front])).status_code == 200

    def overlap(revision, expected):
        response = client.get(path + f"/render.png?revision={revision}")
        assert response.status_code == 200
        assert response.headers["etag"] == f'"board-revision-{revision}-png-v1"'
        _, _, rows = _decoded_png(response.content)
        row = rows[len(rows) // 2]
        x = len(row) // 8 * 4
        assert row[x : x + 4] == expected

    overlap(1, b"\x00\x00\xff\xff")
    for query in ("version=1", "revision=1&version=1"):
        assert client.get(path + "/render.png?" + query).status_code == 422
    assert (
        client.post(
            path + "/apply",
            json={
                "summary": "bring to front",
                "operations": [
                    {
                        "op": "move",
                        "id": "back",
                        "if_revision": 1,
                        "after": {"id": "front", "if_revision": 1},
                        "before": None,
                    }
                ],
            },
        ).status_code
        == 200
    )
    overlap(2, b"\xff\x00\x00\xff")
    for projection in ("scene", "read"):
        assert [
            row["element"]["id"]
            for row in client.get(f"{path}/{projection}").json()["elements"]
        ] == ["front", "back"]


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
    canonical, bounds = canonical_scene([container, stroke])
    assert canonical[1]["pressures"] == [0.2, 0.9, 0.4]
    assert bounds is not None and bounds.width >= 500
    with pytest.raises(BoardError, match="finite"):
        canonical_scene([rectangle(x=float("nan"))])
    with pytest.raises(BoardError, match="valid Unicode"):
        canonical_scene([text(value="\ud800")])
    with pytest.raises(BoardError, match="safe color"):
        canonical_scene([rectangle(strokeColor="#12345")])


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
        pid = 4242

        def __init__(self, *args, **kwargs):
            self.calls = 0

        def communicate(self, payload=None, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise render.subprocess.TimeoutExpired("bun", timeout)

    killed = []
    monkeypatch.setattr(bun.os, "killpg", lambda *args: killed.append(args))
    monkeypatch.setattr(render.shutil, "which", lambda _: "/usr/bin/bun")
    monkeypatch.setattr(render.subprocess, "Popen", TimeoutProcess)
    with pytest.raises(BoardError) as timeout:
        render.render_png([rectangle()])
    assert timeout.value.body["code"] == "render_unavailable"
    assert killed == [(4242, signal.SIGKILL)]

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


def batch(elements):
    return {
        "operations": [{"op": "add", "element": e} for e in elements],
        "summary": "seed",
    }


API = "/board/api/boards"
AGENT = {"X-Neenmachine-Author": "crawler"}


def test_canonical_surface_and_schema(client, monkeypatch):
    monkeypatch.setattr(
        migration, "_schema", lambda _: pytest.fail("request inspected schema")
    )
    assert client.get("/board/healthz").json() == {"status": "ok"}
    board = create(client)
    path = f"{API}/{board['id']}"
    assert set(client.get(API, params={"limit": 1}).json()["items"][0]) == {
        "id",
        "title",
        "revision",
        "updated_at",
    }
    assert not client.get(API, params={"offset": 1}).json()["items"]
    snapshot = client.get(path + "/read")
    assert snapshot.json() == board
    assert snapshot.headers["cache-control"] == "no-store"
    assert client.get(board["render_url"]).content.startswith(b"\x89PNG\r\n\x1a\n")
    accepted = client.post(path + "/apply", json=batch([rectangle()])).json()
    assert set(accepted) == {
        "cursor",
        "board_revision",
        "operation_id",
        "created_ids",
        "element_revisions",
    }
    assert client.get(board["render_url"]).json()["code"] == "stale_revision"
    assert client.get(path + "/history").json()["items"][0]["can_undo"]
    assert (
        client.post(
            f"{path}/operations/{accepted['operation_id']}/undo", json={}
        ).status_code
        == 200
    )
    first = client.get(path + "/history?limit=1").json()
    assert first["items"][0]["summary"] == "undo: seed"
    old = client.get(path + f"/history?limit=1&before={first['next_before']}").json()
    assert old["items"][0]["touched_ids"] == ["shape"]
    assert not old["items"][0]["can_undo"] and old["next_before"] is None
    assert client.get(path + "/history?limit=1&limit=2").status_code == 422
    routes = [
        ("GET", "/document"),
        ("PUT", "/human"),
        ("POST", "/handoff"),
        ("PUT", "/structure"),
        ("POST", "/take-back"),
        ("POST", "/undo"),
        ("POST", "/turns/id/claim"),
        ("POST", "/turns/id/finish"),
    ]
    for method, suffix in routes:
        assert client.request(method, path + suffix).status_code == 404
    assert client.get("/board/api/stream").status_code == 404
    with storage._transaction() as db:
        assert {
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        } - set(runs.SCHEMA_OBJECTS) == set(storage.ELEMENT_TABLES) | {
            "activity_events"
        }


@pytest.mark.parametrize(
    ("body", "media", "status", "code"),
    [
        (b'{"title":"a","title":"b"}', "application/json", 422, "invalid_request"),
        (b'{"title":"a"}', "text/plain", 415, "unsupported_media_type"),
        (b'{"title":"\xff"}', "application/json", 422, "invalid_request"),
        (b'{"title":"\\ud800"}', "application/json", 422, "invalid_request"),
        (b'{"title":"ok","extra":1}', "application/json", 422, "invalid_request"),
        (b'{"title":' + b"9" * 5000 + b"}", "application/json", 422, "invalid_number"),
        (b'{"title":1e9000}', "application/json", 422, "invalid_number"),
        (b"x" * (2 * 1024 * 1024 + 1), "application/json", 413, "board_too_large"),
    ],
)
def test_bounded_json(client, body, media, status, code):
    response = client.post(API, content=body, headers={"content-type": media})
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert response.headers["cache-control"] == "no-store"
    assert client.get(API).json()["total"] == 0


def test_rename_updates_title_and_keeps_revision(client):
    board = create(client, "old name")
    path = f"{API}/{board['id']}"
    client.post(path + "/apply", json=batch([rectangle()]))
    other = create(client, "newer board")
    renamed = client.patch(
        path,
        json={"title": "  new name  "},
        headers={"tailscale-user-login": "owner"},
    )
    assert renamed.status_code == 200, renamed.text
    body = renamed.json()
    assert set(body) == {"id", "title", "revision", "updated_at"}
    assert (body["id"], body["title"], body["revision"]) == (board["id"], "new name", 1)
    assert body["updated_at"] > other["updated_at"]
    assert client.get(API).json()["items"][0] == body
    assert client.get(path + "/read").json()["title"] == "new name"
    assert len(client.get(path + "/history").json()["items"]) == 1
    with storage._transaction() as db:
        row = db.execute(
            "SELECT updated_by, updated_login FROM boards WHERE id=?", (board["id"],)
        ).fetchone()
    assert tuple(row) == ("owner", "owner")


@pytest.mark.parametrize(
    ("body", "media", "status", "code"),
    [
        (b'{"title":"   "}', "application/json", 422, "invalid_request"),
        (
            b'{"title":"' + b"x" * 201 + b'"}',
            "application/json",
            422,
            "invalid_request",
        ),
        (b'{"title":"\\ud800"}', "application/json", 422, "invalid_request"),
        (b'{"title":"ok","extra":1}', "application/json", 422, "invalid_request"),
        (b'{"title":1}', "application/json", 422, "invalid_request"),
        (b"{}", "application/json", 422, "invalid_request"),
        (b'{"title":"ok"}', "text/plain", 415, "unsupported_media_type"),
    ],
)
def test_rename_rejects_invalid_titles(client, body, media, status, code):
    board = create(client, "kept")
    response = client.patch(
        f"{API}/{board['id']}", content=body, headers={"content-type": media}
    )
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert client.get(API).json()["items"][0]["title"] == "kept"


def test_rename_unknown_board(client):
    response = client.patch(f"{API}/missing", json={"title": "x"})
    assert response.status_code == 404
    assert response.json()["code"] == "board_not_found"


@pytest.mark.parametrize(
    ("headers", "name", "login"),
    [
        ({}, "local", None),
        ({"tailscale-user-login": "owner"}, "owner", "owner"),
        (
            [("tailscale-user-login", "first"), ("tailscale-user-login", "second")],
            "local",
            None,
        ),
    ],
)
def test_human_provenance_and_no_presence_gate(client, headers, name, login):
    path = f"{API}/{create(client)['id']}"
    response = client.post(path + "/apply", json=batch([rectangle()]), headers=headers)
    assert response.status_code == 200, response.text
    actor = {"kind": "human", "login": login, "name": name}
    assert client.get(path + "/read").json()["elements"][0]["last_actor"] == actor
    assert client.get(path + "/history").json()["items"][0]["actor"] == actor


def test_guard_and_agent_provenance(client, monkeypatch):
    assert client.post(
        API, headers={"origin": "https://other.invalid"}, json={}
    ).json() == {"detail": "Cross-origin mutation denied"}
    monkeypatch.setenv("NM_ALLOWED_LOGINS", "owner")
    assert client.post(
        API, headers={"tailscale-user-login": "stranger"}, json={}
    ).json() == {"detail": "Tailnet login not allowed"}
    path = f"{API}/{create(client)['id']}"
    assert (
        client.post(
            path + "/presence",
            headers=[("X-Neenmachine-Author", "a"), ("X-Neenmachine-Author", "b")],
            json={"status": "ready"},
        ).status_code
        == 422
    )
    headers = AGENT | {"tailscale-user-login": "owner", "origin": "http://testserver"}
    presence = client.post(
        path + "/presence", headers=headers, json={"status": "ready"}
    ).json()
    result = client.post(
        path + "/apply",
        headers=headers,
        json={
            "operations": [{"op": "delete", "id": "shape", "if_revision": 1}],
            "summary": "remove shape",
            "presence_id": presence["presence_id"],
        },
    )
    assert result.json()["code"] == "element_conflict"
    assert presence["presence"]["actor"] == {
        "kind": "agent",
        "name": "crawler",
        "login": "owner",
    }


def test_selective_undo_after_unrelated_and_exact_touched_conflict(client):
    path = f"{API}/{create(client)['id']}"
    a = client.post(path + "/apply", json=batch([rectangle("a")])).json()
    b = client.post(path + "/apply", json=batch([rectangle("b", x=300)])).json()
    result = client.post(f"{path}/operations/{a['operation_id']}/undo", json={})
    assert result.status_code == 200
    assert [
        e["element"]["id"] for e in client.get(path + "/read").json()["elements"]
    ] == ["b"]
    conflict = client.post(f"{path}/operations/{a['operation_id']}/undo", json={})
    assert conflict.status_code == 409
    assert conflict.json() == {
        "code": "undo_conflict",
        "detail": "operation elements or relationships changed",
        "changed": [{"id": "a", "expected_revision": 1, "current_revision": 2}],
        "retryable": False,
    }
    assert client.get(path + "/read").json()["cursor"] == b["cursor"] + 1


def test_real_busy_is_exact_and_writes_no_fact(client, monkeypatch):
    path = f"{API}/{create(client)['id']}"
    monkeypatch.setattr(nm_core.db, "BUSY_TIMEOUT", 0.001)
    with storage._transaction(write=True):
        response = client.post(path + "/apply", json=batch([rectangle()]))
    assert response.status_code == 503 and response.headers["retry-after"] == "1"
    assert response.json() == {
        "code": "database_busy",
        "detail": "database is busy; retry shortly.",
    }
    assert client.get(path + "/history").json() == {"items": [], "next_before": None}


def test_duplicate_revision_race_has_one_winner_and_no_phantom_fact(client):
    from concurrent.futures import ThreadPoolExecutor

    path = f"{API}/{create(client)['id']}"

    def write():
        return client.post(path + "/apply", json=batch([rectangle()]))

    with ThreadPoolExecutor(2) as pool:
        attempts = [pool.submit(write) for _ in range(2)]
        responses = [attempt.result(timeout=5) for attempt in attempts]
    assert sorted(response.status_code for response in responses) == [200, 409]
    error = next(
        response.json() for response in responses if response.status_code == 409
    )
    assert error == {
        "code": "element_conflict",
        "detail": "one or more elements changed",
        "retryable": True,
        "conflicts": [
            {
                "id": "shape",
                "expected_revision": None,
                "current_revision": 1,
                "current": {
                    "type": "rectangle",
                    "bounds": {"x": 9.5, "y": 9.5, "width": 101.0, "height": 61.0},
                },
            }
        ],
    }
    assert len(client.get(path + "/history").json()["items"]) == 1


def test_bun_subprocesses_are_bounded_across_requests(monkeypatch):
    lock, active, peak, sessions = threading.Lock(), [0], [0], []

    class Process:
        returncode = 0

        def __init__(self, argv, *, stdout, start_new_session=False, **kwargs):
            sessions.append(start_new_session)
            self.stdout = stdout

        def communicate(self, payload=None, timeout=None):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            self.stdout.write(b"{}")

    monkeypatch.setattr(shutil, "which", lambda name: "/bin/bun")
    monkeypatch.setattr(subprocess, "Popen", Process)
    threads = [
        threading.Thread(target=layout.compose_cluster, args=({}, {})) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert peak[0] == 2
    assert all(sessions) and len(sessions) == 8  # timeouts kill the whole group
