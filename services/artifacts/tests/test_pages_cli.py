import json
import os
import socket
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from threading import Thread

import nm_svc_artifacts.page_manifest as manifest
import nm_svc_artifacts.pages as server_pages
import pytest
import uvicorn
from nm_core.manifest import LOOPBACK
from nm_core.pages import isolation_headers
from nm_svc_artifacts.app import app

CLI = Path(__file__).resolve().parents[3] / "web/public/pages/cli"
_loader = SourceFileLoader("nm_pages_cli", str(CLI))
cli = module_from_spec(spec_from_loader("nm_pages_cli", _loader))
_loader.exec_module(cli)


def test_mirrored_constants_match_the_server():
    pages, origin = "https://pages.test:10000", "https://pages.test"
    assert cli.isolation_headers(pages, origin) == isolation_headers(pages, origin)
    for name in (
        "MAX_ARCHIVE_BYTES",
        "MAX_ASSET_BYTES",
        "MAX_SNAPSHOT_BYTES",
        "MAX_FILES",
        "MAX_PATH_BYTES",
        "MAX_PATH_SEGMENTS",
    ):
        assert getattr(cli, name) == getattr(server_pages, name), name
    for name in (
        "MANIFEST_NAME",
        "MANIFEST_SCHEMA",
        "MAX_MANIFEST_BYTES",
        "PAGE_KINDS",
        "COVER_TYPES",
        "MAX_TAGS",
        "TAG_PATTERN",
        "MAX_TEXT_CHARS",
        "MAX_INTEGERS",
        "MANIFEST_KEYS",
        "SNIFF_BYTES",
    ):
        assert getattr(cli, name) == getattr(manifest, name), name


def ftyp(major, *compatible):
    box = major + b"\0\0\0\0" + b"".join(compatible)
    return (len(box) + 8).to_bytes(4, "big") + b"ftyp" + box


@pytest.mark.parametrize(
    "head",
    [
        b"\x89PNG\r\n\x1a\n" + b"\0" * 8,
        b"\xff\xd8\xff\xe0",
        b"RIFF\0\0\0\0WEBPVP8 ",
        ftyp(b"avif"),
        ftyp(b"mif1", b"mif1", b"miaf", b"avis"),
        ftyp(b"isom", b"mp41"),
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    ],
)
def test_mirrored_raster_sniff_matches_the_server(head):
    head = head[: manifest.SNIFF_BYTES]
    assert cli.raster_type(head) == manifest.raster_type(head)


@pytest.fixture
def lesson(tmp_path):
    root = tmp_path / "lesson"
    cli.init("manim-lesson", root)
    return root


def errors(root):
    report = cli.run_check(root)[1]
    return [p["message"] for p in report["problems"] if p["level"] == "error"]


@pytest.mark.parametrize("kind", sorted(cli.TEMPLATES))
def test_every_template_passes_check(tmp_path, kind):
    cli.init(kind, tmp_path / kind)
    assert errors(tmp_path / kind) == []


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("<main>", '<main><base href="./">', "<base> is not allowed"),
        ('src="lesson.mp4"', 'src="missing.mp4"', "'missing.mp4' is missing"),
        ('href="style.css"', 'href="/style.css"', "'/style.css' is root-absolute"),
        (' crossorigin="anonymous"', "", "<track> but no crossorigin"),
        (
            "</main>",
            '<script src="https://evil.example/x.js"></script></main>',
            "external host evil.example",
        ),
    ],
)
def test_check_flags_html_that_breaks_on_the_pages_origin(lesson, old, new, message):
    index = lesson / "index.html"
    index.write_text(index.read_text().replace(old, new, 1))
    assert [e for e in errors(lesson) if message in e], errors(lesson)


def test_check_rejects_svg_covers_by_name_and_by_content(lesson):
    manifest = json.loads((lesson / "page.json").read_text())
    (lesson / "cover.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    (lesson / "fake.png").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    for cover, message in (
        ("cover.svg", "cover must be one of"),
        ("fake.png", "is not image/png"),
    ):
        (lesson / "page.json").write_text(json.dumps({**manifest, "cover": cover}))
        assert [e for e in errors(lesson) if message in e], errors(lesson)


@pytest.fixture
def origin(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    sock = socket.socket()
    sock.bind((LOOPBACK, 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "no startup"
            time.sleep(0.02)
        yield f"http://{LOOPBACK}:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


def run(origin, tmp_path, *args, code=0):
    proc = subprocess.run(
        [sys.executable, "-I", "-S", str(CLI), "--json", "--server", origin, *args],
        env={**os.environ, "HOME": str(tmp_path), "no_proxy": "*"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == code, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def test_publish_and_update_keep_the_page_link(origin, tmp_path, lesson):
    (lesson / ".git").mkdir()
    (lesson / ".git/config").write_text("secret")
    page = run(origin, tmp_path, "publish", str(lesson))
    assert page["title"] == "Lesson title"
    assert page["file_count"] == 6  # .git is skipped

    (lesson / "notes.txt").write_text("extra")
    updated = run(origin, tmp_path, "update", page["id"], str(lesson))
    assert (updated["id"], updated["url"], updated["file_count"]) == (
        page["id"],
        page["url"],
        7,
    )

    (lesson / "index.html").write_text('<base href="./">')
    failed = run(origin, tmp_path, "update", page["id"], str(lesson), code=1)
    assert failed["code"] == "check_failed"
    assert run(origin, tmp_path, "show", page["id"])["file_count"] == 7
