import json
import os
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import time
from base64 import b64decode
from contextlib import contextmanager
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from threading import Thread
from urllib.request import Request, urlopen
from zipfile import ZipFile

import nm_svc_artifacts.page_manifest as manifest
import nm_svc_artifacts.pages as server_pages
import pytest
import uvicorn
from nm_core.manifest import LOOPBACK
from nm_core.pages import isolation_headers
from nm_svc_artifacts.app import app, validate_note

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
        "EMPTY_INDEX",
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
        "SERIES_KEYS",
        "SERIES_SLUG_PATTERN",
        "MAX_SERIES_POSITION",
    ):
        assert getattr(cli, name) == getattr(manifest, name), name
    assert (cli._BASE.pattern, cli._BASE.flags) == (
        server_pages._BASE.pattern,
        server_pages._BASE.flags,
    )


@pytest.mark.parametrize(
    "path",
    [
        "index.html",
        "a b/c.txt",
        "café.png",
        "cafe\u0301.png",
        "a%20b.txt",
        "100%.txt",
        "../evil.txt",
        "a/./b",
        "a//b",
        "a\\b.txt",
        "C:x",
        "a\x00b",
        "a\u200bb",
        "/".join(["d"] * 20),
        "/".join(["d"] * 21),
        "x" * 512,
        "x" * 513,
    ],
)
def test_mirrored_path_rule_matches_the_server(path):
    assert cli._valid_path(path) == server_pages._valid_path(path)


def _manifest(**fields):
    return json.dumps({"schema": 1, **fields}).encode()


MANIFESTS = [
    _manifest(),
    _manifest(title=" T ", subtitle="s", author="a", source_ticket="NM-1"),
    _manifest(title="x" * 200),
    _manifest(title="x" * 201),
    _manifest(subtitle="x" * 301),
    _manifest(author="x" * 101),
    _manifest(source_ticket="x" * 65),
    _manifest(title=" "),
    _manifest(title=5),
    _manifest(title="a\u202eb"),
    _manifest(kind="lesson"),
    _manifest(kind="movie"),
    _manifest(cover="img/c.PNG"),
    _manifest(cover="c.svg"),
    _manifest(cover="../c.png"),
    _manifest(cover="/c.png"),
    _manifest(cover="a\\..\\c.png"),
    _manifest(tags=["A", "a", " b "]),
    _manifest(tags=[f"t{i}" for i in range(12)]),
    _manifest(tags=[f"t{i}" for i in range(13)]),
    _manifest(tags=["-x"]),
    _manifest(tags=["x" * 32]),
    _manifest(tags=["x" * 33]),
    _manifest(tags=[1]),
    _manifest(tags="a"),
    _manifest(duration_sec=0, reading_time_min=600),
    _manifest(duration_sec=86401),
    _manifest(reading_time_min=-1),
    _manifest(duration_sec=True),
    _manifest(duration_sec=1.0),
    _manifest(extra=1),
    _manifest(series={"slug": "linear-algebra", "title": " LA ", "position": 1}),
    _manifest(series={"slug": "a" * 64, "title": "x" * 200, "position": 999}),
    _manifest(series={"slug": "a" * 65, "title": "t", "position": 1}),
    _manifest(series={"slug": "Linear", "title": "t", "position": 1}),
    _manifest(series={"slug": "-a", "title": "t", "position": 1}),
    _manifest(series={"slug": 1, "title": "t", "position": 1}),
    _manifest(series={"slug": "a", "title": "", "position": 1}),
    _manifest(series={"slug": "a", "title": "x" * 201, "position": 1}),
    _manifest(series={"slug": "a", "title": 1, "position": 1}),
    _manifest(series={"slug": "a", "title": "t", "position": 0}),
    _manifest(series={"slug": "a", "title": "t", "position": 1000}),
    _manifest(series={"slug": "a", "title": "t", "position": 1.0}),
    _manifest(series={"slug": "a", "title": "t", "position": True}),
    _manifest(series={"slug": "a", "title": "t", "position": 1, "x": 1}),
    _manifest(series={"slug": "a", "title": "t"}),
    _manifest(series=["a"]),
    b'{"schema": 2}',
    b'{"schema": true}',
    b"{}",
    b"[]",
    b"{",
    b"\xff",
    b'{"schema": 1, "title": "' + b"x" * 64 * 1024 + b'"}',
    b'{"schema": 1, "duration_sec": 1' + b"0" * 5000 + b"}",
]


@pytest.mark.parametrize("raw", MANIFESTS)
def test_mirrored_manifest_parser_matches_the_server(raw):
    def outcome(parse, error):
        try:
            return parse(raw)
        except error as exc:
            return f"error: {exc}"

    assert outcome(cli.parse_manifest, cli.ManifestError) == outcome(
        manifest.parse_manifest, manifest.ManifestError
    )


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


@pytest.mark.parametrize("mime", ["image/png", "image/jpeg", "image/webp"])
@pytest.mark.parametrize(
    "tail", [b"\0\0\0\0IEND\xaeB`\x82", b"x\xff\xd9", b"x\xff\xd9\0\0", b"x\xff", b""]
)
def test_mirrored_cut_off_check_matches_the_server(mime, tail):
    assert cli.cut_off(tail, mime) == manifest.cut_off(tail, mime)


def fill(root):
    """Replace the template placeholders, as an agent must before publishing."""
    for name in ("index.html", "page.json"):
        text = (root / name).read_text()
        for n, placeholder in enumerate(sorted(cli.PLACEHOLDERS)):
            text = text.replace(placeholder, f"Real text {n}")
        (root / name).write_text(text)
    return root


@pytest.fixture
def lesson(tmp_path):
    root = tmp_path / "lesson"
    cli.init("manim-lesson", root)
    return fill(root)


def problems(root, level="error"):
    report = cli.run_check(root)[1]
    return [p["message"] for p in report["problems"] if p["level"] == level]


def errors(root):
    return problems(root)


@pytest.mark.parametrize("kind", sorted(cli.TEMPLATES))
def test_every_template_passes_check_once_its_placeholders_are_replaced(tmp_path, kind):
    root = tmp_path / kind
    cli.init(kind, root)
    assert errors(root) and all("template text" in e for e in errors(root))
    stub = ["captions.vtt, lesson.mp4, poster.png are still the template stub"]
    left = problems(fill(root), "warning")
    assert [m.split(";")[0] for m in left] == (stub if kind == "manim-lesson" else [])
    assert errors(root) == []
    if kind == "manim-lesson":
        # Stand-in media make this an authored bundle without adding a renderer
        # dependency. Leaving the byte-identical scaffold media still warns.
        (root / "captions.vtt").write_text(
            "WEBVTT\n\n00:00.000 --> 00:00.500\nA test cue\n"
        )
        with (root / "lesson.mp4").open("ab") as file:
            file.write(b"\x00\x00\x00\x08free")  # empty MP4 free-space box
        (root / "poster.png").write_bytes(
            b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAACXBIWXMAAAABAAAAAQBP"
                "JcTWAAAAGUlEQVR4nGNkYPjPQApgIUn1qIZRDUNKAwBsIAE94xryDgAAAABJRU5ErkJggg=="
            )
        )
    assert cli.run_check(root)[1]["problems"] == []


QUALITY_PAGE = """<!doctype html>
<html lang="en">
<head>
<title>Quality fixture</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/_kit/v1/nm-page.css">
</head>
<body>
<h1>Quality fixture</h1>
{body}
</body>
</html>
"""


@pytest.mark.parametrize(
    ("good", "bad", "finding", "repair"),
    [
        (
            'rel="stylesheet"',
            'rel="preload"',
            "no house stylesheet",
            "inherit kit fixes",
        ),
        ('lang="en"', 'lang=" "', "missing document language", "set lang on <html>"),
        (
            'name="viewport"',
            'name="description"',
            "missing viewport",
            'add <meta name="viewport"',
        ),
        ('<img alt="">', "<img>", "<img> has no alt", "add descriptive alt text"),
        (
            '<input id="q"><label for="q">Query</label>',
            '<input id="q"><label for="other">Query</label>',
            "<input> has no label",
            "add a matching <label>",
        ),
        ("<h2>Next</h2>", "<h3>Next</h3>", "skips a heading level", "use <h2> here"),
        (
            "<table><caption>Counts</caption></table>",
            "<table></table>",
            "<table> has no caption",
            "add a <caption>",
        ),
        (
            '<p style="width: 100%">Text</p>',
            '<p style="width: 740px">Text</p>',
            "fixed pixel width",
            "use a fluid size",
        ),
        (
            "<style>p {white-space: normal}</style>",
            "<style>p {white-space: nowrap}</style>",
            "nowrap can force sideways scrolling",
            "remove nowrap",
        ),
        (
            "<style>p {color: #234} @media (prefers-color-scheme: dark) {p {color: #abc}}</style>",
            "<style>p {color: #234}</style>",
            "lacks light/dark treatment",
            "pair the base color",
        ),
    ],
    ids=[
        "kit",
        "lang",
        "viewport",
        "alt",
        "label",
        "heading",
        "caption",
        "width",
        "nowrap",
        "color",
    ],
)
def test_design_warning_names_repair(tmp_path, good, bad, finding, repair):
    page = tmp_path / "index.html"
    clean = QUALITY_PAGE.format(body="" if good in QUALITY_PAGE else good)
    page.write_text(clean)
    assert cli.run_check(page)[1]["problems"] == []
    page.write_text(clean.replace(good, bad))
    report = cli.run_check(page)[1]
    assert report["ok"]
    (warning,) = report["problems"]
    assert warning["level"] == "warning" and warning["path"].startswith("index.html")
    assert finding in warning["message"] and repair in warning["message"]


def test_design_lint_skips_examples_and_ordinary_layout(tmp_path):
    body = """<!-- <h6>example</h6><img><input><table></table> -->
<pre>&lt;img&gt; p { width: 999px }</pre>
<script>const html = '<img><input>';</script>
<template><img><h6>Example</h6><style>p {width: 999px}</style></template>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/example.css">
<link rel="stylesheet" href="screen.css">
<figure><div><table><tr><td width="120" style="width: 120px">31</td></tr></table></div>
<figcaption>Counts</figcaption></figure>
<label>Notes<textarea><img></textarea></label>
<button><span>Save</span></button><input type="hidden">
<span id="search">Search</span><input aria-labelledby="search">
"""
    (tmp_path / "index.html").write_text(QUALITY_PAGE.format(body=body))
    (
        tmp_path / "screen.css"
    ).write_text("""/* p { width: 999px; color: red; white-space: nowrap } */
p::before { content: "}; p { width: 990px; color: blue; white-space: nowrap }"; }
p { max-width: 999px; width: 100%; }
figure { width: 800px; max-width: 100%; }
@media (min-width: 800px) { figure {width: 700px; white-space: nowrap;} }
p { color: light-dark(#234, #abc); background: var(--paper); }
""")
    (tmp_path / "unlinked.css").write_text("p { width: 999px; white-space: nowrap }")
    assert cli.run_check(tmp_path)[1]["problems"] == []


def test_design_color_lint_finds_literals_throughout_values(tmp_path):
    page = tmp_path / "index.html"
    html = QUALITY_PAGE.format(body="<style>CSS</style>")
    colors = """.x {
  border: 1px solid #f00;
  background: linear-gradient(#fff, #000);
  color: var(--ink, #123);
  box-shadow: 0 0 4px rgb(0 0 0 / 30%);
  text-shadow: 1px 1px red;
}"""
    base = """:root { color-scheme: light dark; }
.y {
  --label: '#abc red rgb(0 0 0)';
  --other-label: "#def white";
  --image: url(red.svg#abc) url("red).svg#abc");
  background: var(--blue-tint) url(#abc), url("#def");
  color: var(--ink, light-dark(#123, #abc));
}"""
    for name in ("red.svg", "red).svg"):
        (tmp_path / name).write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    page.write_text(html.replace("CSS", f"{base}\n{colors}"))
    messages = problems(tmp_path, "warning")
    assert [
        msg.partition("custom color (")[2].partition(")")[0] for msg in messages
    ] == [
        "border",
        "background",
        "color",
        "box-shadow",
        "text-shadow",
    ]
    page.write_text(
        html.replace(
            "CSS",
            f"""{base}
@media (prefers-color-scheme: light) {{ {colors} }}
@media (prefers-color-scheme: dark) {{ {colors} }}""",
        )
    )
    assert cli.run_check(tmp_path)[1]["problems"] == []


def test_design_phone_lint_skips_desktop_and_uncertain_media(tmp_path):
    page = tmp_path / "index.html"
    html = QUALITY_PAGE.format(body="<style>CSS</style>")
    rule = ".x { width: 700px; white-space: nowrap; }"
    queries = (
        "screen and (min-width: 800px)",
        "(prefers-color-scheme: dark) and (min-width: 800px)",
        "screen and (width > 800px)",
        "print",
        "not screen and (min-width: 800px)",
        "(min-width: 800px), (orientation: landscape)",
        "screen and (max-width: 389px)",
    )
    css = "\n".join(f"@media {query} {{ {rule} }}" for query in queries)
    css += (
        f"\n@media {queries[0]} {{ @media (prefers-color-scheme: dark) {{ {rule} }} }}"
    )
    page.write_text(html.replace("CSS", css))
    assert cli.run_check(page)[1]["problems"] == []

    for css in (
        rule,
        f"@media (prefers-color-scheme: dark) {{ {rule} }}",
        f"@media only screen and (min-width: 390px) and (max-width: 550px) {{ {rule} }}",
    ):
        page.write_text(html.replace("CSS", css))
        width, nowrap = problems(page, "warning")
        assert "fixed pixel width" in width and "white-space: nowrap" in nowrap


def test_design_css_shared_bundle_files_and_color_opt_in(tmp_path):
    kit = '<link rel="stylesheet" href="/_kit/v1/nm-page.css">'
    html = QUALITY_PAGE.format(
        body='<link rel="stylesheet" href="css/theme.css?v=1">'
    ).replace(kit, "")
    (tmp_path / "index.html").write_text(html)
    sub = tmp_path / "css"
    sub.mkdir()
    css = sub / "theme.css"
    css.write_text(
        "/* declarations */\n:root { --accent: #432; }\n.pane { min-width: 500px; }"
    )
    (tmp_path / "second.htm").write_text(html)
    warnings = cli.run_check(tmp_path)[1]["problems"]
    assert [p["path"] for p in warnings] == [
        "css/theme.css:3",
        "index.html",
        "second.htm",
    ]
    (tmp_path / "second.htm").write_text(
        html.replace(
            "</head>", '<meta name="color-scheme" content="dark light"></head>'
        )
    )
    warnings = cli.run_check(tmp_path)[1]["problems"]
    assert [p["path"] for p in warnings] == [
        "css/theme.css:2",
        "css/theme.css:3",
        "index.html",
        "second.htm",
    ]
    assert "lacks light/dark treatment" in warnings[0]["message"]
    css.write_text(
        ":root { color-scheme: light dark; --accent: #432; }\n/* @media (prefers-color-scheme: dark) { :root { --accent: #fff; } } */"
    )
    assert "lacks light/dark treatment" in problems(tmp_path, "warning")[0]
    with css.open("a") as file:
        file.write(
            "\n@media (prefers-color-scheme: dark) { :root { --accent: #abc; } }"
        )
    assert (
        len(problems(tmp_path, "warning")) == 2
    )  # only missing kit, once per HTML document


def test_design_warnings_print_in_order_and_do_not_change_check_exit(tmp_path):
    page = tmp_path / "index.html"
    html = QUALITY_PAGE.format(body="<img>\n<h3>Next</h3>")
    page.write_text(html)
    host = "http://127.0.0.1:1"
    stdout, stderr = plain(host, tmp_path, "check", str(page))
    assert not stderr
    assert stdout.splitlines() == [
        'warning: index.html:10: <img> has no alt; add descriptive alt text, or alt="" if decorative',
        "warning: index.html:11: <h3> skips a heading level; use <h2> here or add the missing parent heading",
        f"ok: 1 files, {len(html)} bytes",
    ]
    page.write_text(
        html.replace("<img>", '<img src="missing.png">').replace(
            "</head>", '<base href="./"></head>'
        )
    )
    stdout, stderr = plain(host, tmp_path, "check", str(page), code=1)
    assert not stderr
    assert [line.split(":", 1)[0] for line in stdout.splitlines()] == [
        "error",
        "error",
        "warning",
        "warning",
        "failed",
    ]
    assert "failed: 2 error(s)" in stdout
    result = run(host, tmp_path, "check", str(page), code=1)
    assert not result["ok"]
    assert [p["level"] for p in result["problems"]] == [
        "error",
        "error",
        "warning",
        "warning",
    ]


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("<header>", '<base href="./"><header>', "<base> is not allowed"),
        ('src="lesson.mp4"', 'src="missing.mp4"', "'missing.mp4' is missing"),
        ('src="lesson.mp4"', 'src="/lesson.mp4"', "'/lesson.mp4' is root-absolute"),
        ("/_kit/v2/nm-page.js", "/_kit/v3/nm-page.js", "is not a kit file"),
        ("/_kit/v2/nm-page.js", "/_kit/v1/missing.js", "is not a kit file"),
        ("/_kit/v2/nm-page.js", "/_kit/v1/../x.js", "is not a kit file"),
        ("/_kit/v2/nm-page.js", "/_kit/v1/%2e%2e/x.js", "is not a kit file"),
        (' crossorigin="anonymous"', "", "<track> but no crossorigin"),
        (
            "</main>",
            '<script src="https://evil.example/x.js"></script></main>',
            "external host evil.example",
        ),
        ("</main>", '<script>s = "<BASE href=x>"</script></main>', "<base>"),
        ("</main>", '<a href="sub/">s</a></main>', "'sub/' is a directory link"),
        ("</main>", '<iframe src="poster.png"></iframe></main>', "<iframe> is blocked"),
    ],
)
def test_check_flags_html_that_breaks_on_the_pages_origin(lesson, old, new, message):
    index = lesson / "index.html"
    index.write_text(index.read_text().replace(old, new, 1))
    assert [e for e in errors(lesson) if message in e], errors(lesson)


@pytest.mark.parametrize("blank", ["", " \n\t "])
def test_check_refuses_a_blank_index_html(tmp_path, blank):
    page = tmp_path / "empty.html"
    page.write_text(blank)
    assert errors(page) == [cli.EMPTY_INDEX]


def test_kit_files_mirror_the_served_kit():
    kit = CLI.parents[2] / "kit"
    served = {
        f"/_kit/{f.relative_to(kit).as_posix()}"
        for f in kit.rglob("*")
        if f.is_file() and not f.name.startswith(".")  # Caddy hides dotfiles
    }
    assert cli.KIT_FILES == served
    assert {f.name for f in (kit / "v2/fonts").iterdir()} == {
        "IoskeleyMono-Regular-ui.woff2",
        "IoskeleyMono-Regular.woff2",
        "IoskeleyMono-Medium-ui.woff2",
        "IoskeleyMono-Medium.woff2",
        "IoskeleyMono-OFL.txt",
    }
    css = (kit / "v2/nm-page.css").read_text()
    for name in (
        "body-font",
        "heading-font",
        "structure-font",
        "serif",
        "sans",
        "mono",
    ):
        assert f'--{name}: "Ioskeley Mono", ui-monospace, monospace;' in css


@pytest.mark.parametrize(
    ("topic", "example"),
    [
        ("customize", "@media (prefers-color-scheme: dark)"),
        ("blocks", '<main class="page">'),
        ("quality", 'nm-pages publish ./report --title "Release report"'),
    ],
)
def test_guide_offline(tmp_path, topic, example):
    # A fresh home and an invalid explicit origin catch config/server resolution.
    command = [sys.executable, str(CLI), "--server", "not-an-origin"]
    env = {**os.environ, "HOME": str(tmp_path)}
    proc = subprocess.run(
        [*command, "guide", topic],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert example in proc.stdout

    result = subprocess.run(
        [*command, "--json", "guide", topic],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"topic": topic, "guide": proc.stdout.rstrip()}

    kit = CLI.parents[2] / "kit"
    css = (kit / "v2/nm-page.css").read_text()
    for kit_path in set(re.findall(r"/_kit/[\w./-]+", proc.stdout)):
        assert kit_path in cli.KIT_FILES
        assert (kit / kit_path.removeprefix("/_kit/")).is_file()
    if topic == "customize":
        properties = set(re.findall(r"--[a-z][a-z0-9-]*", proc.stdout))
        assert properties == {
            name
            for name in re.findall(r"(--[a-z][a-z0-9-]*)(?=[:),])", css)
            if not name.startswith("--nm-")
        }
    if topic == "blocks":
        markup = "\n".join(
            line.strip() for line in proc.stdout.splitlines() if line.startswith("  ")
        )
        examples = re.findall(r'class="([^"]+)"', proc.stdout)
        for name in set(" ".join(examples).split()) - {"language-javascript"}:
            assert re.search(rf"\.{re.escape(name)}(?![\w-])[^{{]*{{", css), name

        for selector in (
            ".page > .wide",
            ".split",
            "section > ol.steps",
            "ul.legend",
            "section.decision",
        ):
            assert re.search(
                rf"(?:^|[\s,]){re.escape(selector)}\s*\{{", css, re.MULTILINE
            ), selector
        assert '<figure class="wide">' in markup
        assert '<div class="wide">\n<table class="text" tabindex="0"' in markup
        assert '<div class="split">\n<section>' in markup
        assert re.search(
            r'<section aria-labelledby="next-steps">\n<h2 id="next-steps">[^<]+</h2>\n<ol class="steps">\n<li>',
            markup,
        )
        assert '<ul class="legend" role="list" aria-label=' in markup
        assert '<section class="decision" aria-labelledby=' in markup


def test_pages_cli_guide_customize_recipe_wraps_long_urls():
    guide = subprocess.check_output(
        [sys.executable, str(CLI), "guide", "customize"], text=True, timeout=5
    )
    recipe = guide.split("Recipe: technical report.", 1)[1].split("Recipe:", 1)[0]
    wrap_rule = r"(?m)^  \.callout\s*\{\s*overflow-wrap:\s*anywhere;\s*\}"
    assert re.search(wrap_rule, recipe), (
        "the copyable theme.css must wrap long callout URLs"
    )


def test_pages_kit_headings_wrap_long_content():
    css = (CLI.parents[2] / "kit/v2/nm-page.css").read_text()
    for heading in ("h1", "h2", "h3"):
        wrap_rule = (
            rf"(?:^|,)\s*{heading}\s*(?:,\s*h[123]\s*)*\{{"
            r"[^}]*\boverflow-wrap:\s*anywhere\s*;"
        )
        assert re.search(wrap_rule, css, re.MULTILINE), (
            f"{heading} must wrap unbroken text"
        )


def test_check_accepts_every_kit_file(lesson):
    index = lesson / "index.html"
    links = "".join(f'<script src="{name}?v=1"></script>' for name in cli.KIT_FILES)
    index.write_text(index.read_text().replace("</main>", links + "</main>"))
    assert errors(lesson) == []


@pytest.mark.parametrize(
    ("link", "suggestion"),
    [
        ("/_kit/v2/nm_page.css", "/_kit/v2/nm-page.css"),
        ("/_kit/v1/nm_page.js", "/_kit/v1/nm-page.js"),
        ("_kit/v1/nm-page.css", "/_kit/v1/nm-page.css"),
        ("/_KIT/v1/nm-page.css", "/_kit/v1/nm-page.css"),
        ("../_kit/v1/nm-page.js", "/_kit/v1/nm-page.js"),
        ("/_kit/v1/katex-0.16.0/katex.min.css", "/_kit/v1/katex-0.19.1/katex.min.css"),
        ("\u00a0/_kit/v1/nm-page.css", "/_kit/v1/nm-page.css"),  # browsers keep U+00A0
    ],
)
def test_check_names_the_nearest_kit_file(lesson, link, suggestion):
    index = lesson / "index.html"
    index.write_text(
        index.read_text().replace(
            "</main>", f'<link rel="stylesheet" href="{link}"></main>'
        )
    )
    hint = "(kit paths start with /_kit/ and are case-sensitive)"
    assert errors(lesson) == [
        f"{link!r} is not a kit file; did you mean {suggestion!r}? {hint}"
    ]


def test_check_strips_only_the_whitespace_browsers_strip(lesson):
    index = lesson / "index.html"
    links = '<link rel="stylesheet" href="\x01 /_kit/v1/nm-\tpage.css\n ">'
    index.write_text(index.read_text().replace("</main>", links + "</main>"))
    assert errors(lesson) == []


def test_preview_proxies_only_kit_files(lesson, monkeypatch, capsys):
    monkeypatch.setenv("NM_PAGES_SERVER", "http://127.0.0.1:9")
    httpd = cli.ThreadingHTTPServer(
        (LOOPBACK, 0), cli.preview_handler(lesson, cli.isolation_headers("x", "x"))
    )
    Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        statuses = {}
        for path in (
            "/_kit/v1/nm-page.css",
            "/_kit/v2/nm-page.css",
            "/_kit/v1/missing.css",
            "/_kit/v1/../../s/token/index.html",
            "/_kit/v1/%2e%2e/x",
            "/_kit/v3/nm-page.css",
        ):
            conn = cli.http.client.HTTPConnection(
                LOOPBACK, httpd.server_address[1], timeout=10
            )
            conn.request("GET", path)
            statuses[path] = conn.getresponse().status
            conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    # Only the kit file reaches the (unusable) upstream; the rest never leave preview.
    assert statuses == {
        "/_kit/v1/nm-page.css": 502,
        "/_kit/v2/nm-page.css": 502,
    } | dict.fromkeys(list(statuses)[2:], 404)
    assert "http://127.0.0.1:9 is an HTTP dev server" in capsys.readouterr().err


SHOT_NAMES = [
    "1440x900-light.png",
    "1440x900-dark.png",
    "390x844-light.png",
    "390x844-dark.png",
]


@pytest.fixture
def fake_chrome(tmp_path, monkeypatch):
    executable = tmp_path / "bin with spaces" / "chromium"
    executable.parent.mkdir()
    executable.write_text(
        f"#!{sys.executable}\n"
        + r"""
import base64, json, os, struct, subprocess, sys, time, zlib
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

assert '--headless' in sys.argv and '--remote-debugging-pipe' in sys.argv
assert not any(arg.startswith('--remote-debugging-port') for arg in sys.argv)
profile = Path(next(arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--user-data-dir=')))
profile.mkdir()
log = Path(os.environ['FAKE_BROWSER_LOG'])
mode = os.environ.get('FAKE_BROWSER_MODE') if log.exists() else ''
frame_reads = 0

def send(payload):
    if sid:
        payload['sessionId'] = sid
    os.write(4, json.dumps(payload).encode() + b'\0')

def lifecycle():
    send({'method':'Page.lifecycleEvent','params':{'name':'load','frameId':'frame','loaderId':'loader'}})

def chunk(name, data):
    return struct.pack('>I', len(data)) + name + data + struct.pack('>I', zlib.crc32(name + data))

pending = b''
while incoming := os.read(3, 65536):
    pending += incoming
    while b'\0' in pending:
        raw, pending = pending.split(b'\0', 1)
        command = json.loads(raw)
        method, params, sid = command['method'], command['params'], command.get('sessionId')
        result = {}
        if method == 'Target.createTarget':
            assert params == {'url':'about:blank'}
            result = {'targetId':'tab'}
        elif method == 'Browser.close':
            sys.exit(0)
        elif method == 'Target.attachToTarget':
            result = {'sessionId':'session'}
        elif method == 'Emulation.setDeviceMetricsOverride':
            w, h = params['width'], params['height']
            assert params['deviceScaleFactor'] == 1 and params['mobile'] is False
        elif method == 'Emulation.setEmulatedMedia':
            feature, = params['features']
            assert feature['name'] == 'prefers-color-scheme'
            theme = feature['value']
        elif method == 'Page.navigate':
            url = params['url']
            assert urlsplit(url).hostname == '127.0.0.1'
            record = {'url':url,'pid':os.getpid(),'profile':str(profile),'width':w,'height':h,'theme':theme}
            if mode in ('exit', 'timeout', 'cancel'):
                child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
                record['child'] = child.pid
            with log.open('a') as f:
                f.write(json.dumps(record) + '\n')
            if mode == 'exit':
                sys.exit(9)
            if mode in ('timeout','cancel'):
                time.sleep(60)
            if os.environ.get('FAKE_BROWSER_FETCH'):
                local = url.removesuffix('/s/preview/')
                opener = build_opener(ProxyHandler({}))
                records = []
                for target in [url, url + 'poster.png', url + 'interaction.js', local + '/_kit/v1/nm-page.css']:
                    with opener.open(target, timeout=5) as r:
                        records.append([r.geturl(), dict(r.headers), r.read().hex()])
                with Path(os.environ['FAKE_BROWSER_FETCH']).open('a') as f:
                    f.write(json.dumps(records) + '\n')
            result = {'frameId':'frame','loaderId':'loader'}
            lifecycle()  # Events may precede the response.
        elif method == 'Page.getFrameTree':
            frame_reads += 1
            target = 'https://example.test/not-the-preview' if mode == 'redirect' or (mode == 'late-redirect' and frame_reads == 2) else url
            result = {'frameTree':{'frame':{'url':target,'loaderId':'loader'}}}
        elif method == 'Page.captureScreenshot':
            assert params == {'format':'png'}
            if mode == 'wrong-size':
                w -= 1
            color = 255 if theme == 'light' else 0
            png = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 0, 0, 0, 0))
            png += chunk(b'IDAT', zlib.compress((b'\x00' + bytes([color]) * w) * h))
            if mode != 'truncated':
                png += chunk(b'IEND', b'')
            result = {'data':base64.b64encode(png).decode()}
        else:
            assert method in ('Page.enable','Page.setLifecycleEventsEnabled'), method
        send({'id':command['id'], 'result':result})
"""
    )
    executable.chmod(0o755)
    log = tmp_path / "browser.jsonl"
    monkeypatch.setenv("FAKE_BROWSER_LOG", str(log))
    monkeypatch.setenv("PATH", str(executable.parent))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    return log


def browser_runs(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def variant(run):
    return f"{run['width']}x{run['height']}-{run['theme']}.png"


def stopped_preview(url):
    port = int(url.split(":")[2].split("/")[0])
    with socket.socket() as conn:
        conn.settimeout(1)
        with pytest.raises(ConnectionRefusedError):
            conn.connect((LOOPBACK, port))


def _signal_command(cmd, *, ignore_signals=()):
    # Set kernel signal dispositions before exec so Python starts with that exact
    # inherited state, independent of pytest/xdist and without fork preexec_fn.
    dispositions = {signal.SIGINT: signal.SIG_DFL, signal.SIGTERM: signal.SIG_DFL}
    for sig in ignore_signals:
        dispositions[sig] = signal.SIG_IGN
    setup = "; ".join(
        [
            "import os, signal, sys",
            *(
                f"signal.signal(signal.{sig.name}, signal.{disp.name})"
                for sig, disp in dispositions.items()
            ),
            "os.execv(sys.argv[1], sys.argv[1:])",
        ]
    )
    return [sys.executable, "-I", "-S", "-c", setup, *cmd]


def _close_streams(proc):
    for stream in (proc.stdout, proc.stderr, proc.stdin):
        if stream is not None and not stream.closed:
            stream.close()


def _drain_available_bytes(stream, *, max_bytes=65536):
    if stream is None or stream.closed:
        return b""
    fd = stream.fileno()
    chunks = []
    remaining = max_bytes
    orig_blocking = os.get_blocking(fd)
    try:
        os.set_blocking(fd, False)
        while remaining > 0:
            ready, _, _ = select.select([fd], [], [], 0)
            if not ready:
                break
            try:
                data = os.read(fd, min(32768, remaining))
            except BlockingIOError:
                break
            if not data:
                break
            chunks.append(data)
            remaining -= len(data)
    finally:
        try:
            os.set_blocking(fd, orig_blocking)
        except OSError:
            pass
    return b"".join(chunks)


def _combine_output(captured, drained, prefix=""):
    if isinstance(captured, bytes):
        text = (captured + drained).decode("utf-8", errors="replace")
    else:
        text = (captured or "") + drained.decode("utf-8", errors="replace")
    return prefix + text


def _kill_and_reap(proc, *, timeout=5, stdout_prefix="", stderr_prefix="", reason=None):
    if proc.poll() is None:
        proc.kill()
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return stdout_prefix + (stdout or ""), stderr_prefix + (stderr or "")
    except subprocess.TimeoutExpired as exc:
        reap_note = ""
        try:
            deadline = time.monotonic() + timeout
            if proc.poll() is None:
                proc.kill()
            remaining = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                reap_note = (
                    f"; direct child pid={proc.pid} did not exit within {timeout}s"
                )
            stdout = _combine_output(
                exc.output, _drain_available_bytes(proc.stdout), stdout_prefix
            )
            stderr = _combine_output(
                exc.stderr, _drain_available_bytes(proc.stderr), stderr_prefix
            )
        finally:
            _close_streams(proc)
        context = f"{reason}; " if reason else ""
        pytest.fail(
            f"{context}killed child streams stayed open after {timeout}s "
            f"(returncode={proc.returncode}{reap_note}); "
            f"stdout={stdout!r}, stderr={stderr!r}"
        )


def _read_preview_url(proc, *, timeout=5):
    deadline = time.monotonic() + timeout
    fd = proc.stdout.fileno()
    buf = bytearray()
    timed_out = False
    orig_blocking = os.get_blocking(fd)
    try:
        os.set_blocking(fd, False)
        while len(buf) < 4096:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                timed_out = True
                break
            try:
                chunk = os.read(fd, 1)
            except BlockingIOError:
                continue
            if not chunk:
                break
            buf.extend(chunk)
            if chunk == b"\n":
                break
    finally:
        try:
            os.set_blocking(fd, orig_blocking)
        except OSError:
            pass
    line = buf.decode("utf-8", errors="replace")
    if timed_out:
        reason = f"preview did not print startup line within {timeout}s"
        stdout, stderr = _kill_and_reap(
            proc, timeout=timeout, stdout_prefix=line, reason=reason
        )
        pytest.fail(f"{reason}; stdout={stdout!r}, stderr={stderr!r}")
    if not line.endswith("\n") or not line.startswith("preview: http://127.0.0.1:"):
        reason = f"unexpected preview startup line {line!r}"
        stdout, stderr = _kill_and_reap(
            proc, timeout=timeout, stdout_prefix=line, reason=reason
        )
        pytest.fail(f"{reason}; stdout={stdout!r}, stderr={stderr!r}")
    return line.split()[1]


def _stop_preview_child(proc, sig, *, timeout=5):
    if proc.poll() is None:
        proc.send_signal(sig)
    try:
        return proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        reason = f"preview child did not exit within {timeout}s after {sig.name}"
        stdout, stderr = _kill_and_reap(proc, timeout=timeout, reason=reason)
        pytest.fail(f"{reason}; stdout={stdout!r}, stderr={stderr!r}")


@contextmanager
def _preview_child(cmd, *, env=None, ignore_signals=(), timeout=5):
    proc = subprocess.Popen(
        _signal_command(cmd, ignore_signals=ignore_signals),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield proc
    finally:
        try:
            if proc.poll() is None:
                _kill_and_reap(proc, timeout=timeout)
            else:
                proc.wait(timeout=timeout)
        finally:
            _close_streams(proc)


def test_preview_help_and_loopback_only_arguments(lesson, fake_chrome, tmp_path):
    command = [sys.executable, str(CLI)]
    for args in (["--help"], ["preview", "--help"]):
        result = subprocess.run(
            [*command, *args], check=False, capture_output=True, text=True, timeout=5
        )
        assert result.returncode == 0 and "--screenshots DIR" in result.stdout
        assert "Chrome/Chromium" in result.stdout
    output = tmp_path / "shots"
    for target, flags in (
        ("https://example.test/page", []),
        (lesson, ["--host", "0.0.0.0"]),
        (lesson, ["--url", "https://example.test/"]),
        (lesson, ["--browser-args=--disable-web-security"]),
    ):
        result = subprocess.run(
            [
                *command,
                "--json",
                "preview",
                str(target),
                "--screenshots",
                str(output),
                *flags,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert result.returncode == 2
        assert json.loads(result.stdout)["code"] == (
            "usage" if flags else "invalid_path"
        )
    assert not fake_chrome.exists() and not output.exists()


def test_screenshots_reuse_preview_with_production_assets(
    lesson, fake_chrome, tmp_path, monkeypatch
):
    script = lesson / "interaction.js"
    script.write_text(
        "document.querySelector('button').onclick = () => document.title = 'clicked';"
    )
    html = lesson / "index.html"
    html.write_text(
        html.read_text().replace(
            "</head>", '<script defer src="interaction.js"></script></head>'
        )
    )
    kit = CLI.parents[2] / "kit/v1/nm-page.css"

    # Keep a real loopback HTTP round trip for the existing kit proxy, too.
    class Kit(cli.BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/_kit/v1/nm-page.css"
            self.send_response(200)
            self.send_header("Content-Type", "text/css")
            self.end_headers()
            self.wfile.write(kit.read_bytes())

    output = tmp_path / "--user-data-dir=with spaces;shots"
    output.mkdir()
    fetch = tmp_path / "responses.jsonl"
    monkeypatch.setenv("FAKE_BROWSER_FETCH", str(fetch))
    created = []
    server = cli.ThreadingHTTPServer

    def track_server(address, handler):
        assert address == (LOOPBACK, 0)
        httpd = server(address, handler)
        created.append(httpd.server_address)
        return httpd

    with server((LOOPBACK, 0), Kit) as upstream:
        thread = Thread(target=upstream.serve_forever)
        thread.start()
        try:
            monkeypatch.setattr(
                cli, "kit_origin", lambda: f"http://127.0.0.1:{upstream.server_port}"
            )
            monkeypatch.setattr(cli, "ThreadingHTTPServer", track_server)
            args = cli.parser().parse_args(
                ["preview", str(lesson), "--port", "0", "--screenshots", str(output)]
            )
            result = cli.execute(args)
        finally:
            upstream.shutdown()
            thread.join(timeout=5)
    paths = [output / n for n in SHOT_NAMES]
    assert result == {"screenshots": list(map(str, paths))}
    assert cli.human(args, result).splitlines() == list(map(str, paths))
    assert set(output.iterdir()) == set(paths)
    assert len(created) == 1
    local = f"http://127.0.0.1:{created[0][1]}"
    url = local + "/s/preview/"
    runs = browser_runs(fake_chrome)
    assert [variant(r) for r in runs] == SHOT_NAMES
    assert {r["url"] for r in runs} == {url}
    profiles = set()
    for run, path in zip(runs, paths, strict=True):
        size, _ = path.stem.split("-")
        actual = path.read_bytes()
        assert tuple(
            int.from_bytes(actual[i : i + 4], "big") for i in (16, 20)
        ) == tuple(map(int, size.split("x")))
        profile = Path(run["profile"])
        assert not profile.parent.exists()
        profiles.add(profile)
    assert len(profiles) == 4
    lines = fetch.read_text().splitlines()
    assert len(lines) == 4
    for line in lines:
        responses = json.loads(line)
        assert [bytes.fromhex(r[2]) for r in responses] == [
            p.read_bytes() for p in (html, lesson / "poster.png", script, kit)
        ]
        for _, headers, _ in responses:
            assert isolation_headers(local, local).items() <= headers.items()
    stopped_preview(url)


def test_missing_browser_leaves_ordinary_preview_and_check_working(lesson, tmp_path):
    # Ignore Applications even if the test host has a browser installed.
    launcher = "import runpy, sys; sys.platform = 'linux'; runpy.run_path(sys.argv.pop(1), run_name='__main__')"
    env = {**os.environ, "PATH": "", "HOME": str(tmp_path)}
    cmd = [sys.executable, "-I", "-S", "-c", launcher, str(CLI)]
    output = tmp_path / "shots"
    result = subprocess.run(
        [*cmd, "preview", str(lesson), "--port", "0", "--screenshots", str(output)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 2, result.stderr
    assert "install Google Chrome" in result.stderr and "PATH" in result.stderr
    assert result.stdout == "" and not output.exists()
    check = subprocess.run(
        [*cmd, "check", str(lesson)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert check.returncode == 0 and check.stdout.splitlines()[-1].startswith("ok:")
    with _preview_child(
        [*cmd, "preview", str(lesson), "--port", "0"], env=env
    ) as child:
        url = _read_preview_url(child)
        with urlopen(url, timeout=5) as response:
            assert response.read() == (lesson / "index.html").read_bytes()
        stdout, stderr = _stop_preview_child(child, signal.SIGINT)
    assert child.returncode == 0, stderr
    assert stdout.splitlines() == [f"stopped {url.removesuffix(cli.PREVIEW_PREFIX)}"]
    stopped_preview(url)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_preview_exits_cleanly_on_signals_after_inherited_sig_ign(
    lesson, tmp_path, sig
):
    env = {**os.environ, "HOME": str(tmp_path)}
    cmd = [sys.executable, "-I", "-S", str(CLI), "preview", str(lesson), "--port", "0"]
    with _preview_child(cmd, env=env, ignore_signals=(sig,)) as child:
        url = _read_preview_url(child)
        stdout, stderr = _stop_preview_child(child, sig)
    assert child.returncode == 0, stderr
    assert stdout.splitlines() == [f"stopped {url.removesuffix(cli.PREVIEW_PREFIX)}"]
    stopped_preview(url)


def test_read_preview_url_bounds_partial_startup_output():
    script = (
        "import sys, time; "
        "sys.stdout.write('preview: partial'); sys.stdout.flush(); "
        "sys.stderr.write('partial-startup-stderr\\n'); sys.stderr.flush(); "
        "time.sleep(1.5); "
        "sys.stdout.write('LATE\\n'); sys.stdout.flush()"
    )
    cmd = [sys.executable, "-I", "-S", "-c", script]
    start = time.monotonic()
    with (
        _preview_child(cmd, timeout=0.5) as child,
        pytest.raises(pytest.fail.Exception) as caught,
    ):
        _read_preview_url(child, timeout=0.2)
    elapsed = time.monotonic() - start
    message = str(caught.value)
    assert elapsed < 1.0, f"blocked for {elapsed:.2f}s: {message}"
    assert "within 0.2s" in message
    assert "preview: partial" in message
    assert "partial-startup-stderr" in message
    assert "LATE" not in message
    assert child.poll() is not None


@pytest.mark.parametrize("sig", [None, signal.SIGINT, signal.SIGTERM])
def test_preview_launcher_sets_inherited_signal_disposition(sig):
    probe = [
        sys.executable,
        "-I",
        "-S",
        "-c",
        (
            "import json, signal; "
            "print(json.dumps({"
            "'SIGINT': signal.getsignal(signal.SIGINT) is signal.SIG_IGN, "
            "'SIGTERM': signal.getsignal(signal.SIGTERM) is signal.SIG_IGN, "
            "'SIGINT_DEFAULT': signal.getsignal(signal.SIGINT) is signal.default_int_handler, "
            "'SIGTERM_DEFAULT': signal.getsignal(signal.SIGTERM) is signal.SIG_DFL"
            "}))"
        ),
    ]
    if sig is None:
        wrapped = [
            sys.executable,
            "-I",
            "-S",
            "-c",
            (
                "import os, signal, sys; "
                "signal.signal(signal.SIGINT, signal.SIG_IGN); "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "os.execv(sys.argv[1], sys.argv[1:])"
            ),
            *_signal_command(probe),
        ]
        proc = subprocess.run(
            wrapped, check=False, capture_output=True, text=True, timeout=5
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == {
            "SIGINT": False,
            "SIGTERM": False,
            "SIGINT_DEFAULT": True,
            "SIGTERM_DEFAULT": True,
        }
        return
    with _preview_child(probe, ignore_signals=(sig,)) as child:
        stdout, stderr = child.communicate(timeout=5)
    assert child.returncode == 0, stderr
    state = json.loads(stdout)
    other = signal.SIGTERM if sig is signal.SIGINT else signal.SIGINT
    assert state[sig.name] is True
    assert state[other.name] is False
    assert state[f"{other.name}_DEFAULT"] is True


@pytest.mark.parametrize("via", ["kill_and_reap", "stop_preview_child"])
def test_second_timeout_reaps_child_and_preserves_diagnostics(tmp_path, via):
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import os, pathlib, subprocess, sys, time; "
        "g = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(30)']); "
        "sys.stdout.write('child-stdout-diag\\n'); sys.stdout.flush(); "
        "sys.stderr.write('child-stderr-diag\\n'); sys.stderr.flush(); "
        "p = pathlib.Path(sys.argv[1]); "
        "tmp = p.with_suffix('.tmp'); "
        "tmp.write_text(str(g.pid)); "
        "os.replace(tmp, p); "
        "time.sleep(30)"
    )
    cmd = [sys.executable, "-I", "-S", "-c", script, str(pid_file)]
    ignore = (signal.SIGINT,) if via == "stop_preview_child" else ()
    try:
        with _preview_child(cmd, ignore_signals=ignore, timeout=0.2) as child:
            deadline = time.monotonic() + 5
            while not pid_file.exists():
                assert time.monotonic() < deadline and child.poll() is None
                time.sleep(0.01)
            start = time.monotonic()
            with pytest.raises(pytest.fail.Exception) as caught:
                if via == "kill_and_reap":
                    _kill_and_reap(child, timeout=0.2)
                else:
                    _stop_preview_child(child, signal.SIGINT, timeout=0.2)
            elapsed = time.monotonic() - start
            assert elapsed < 2.0
            assert child.poll() is not None
            assert child.stdout.closed and child.stderr.closed
            message = str(caught.value)
            if via == "stop_preview_child":
                assert "SIGINT" in message
            assert "child-stdout-diag" in message
            assert "child-stderr-diag" in message
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
    if via == "kill_and_reap":
        r_fd, w_fd = os.pipe()
        with os.fdopen(r_fd, "rb") as reader, os.fdopen(w_fd, "wb") as writer:
            writer.write(b"pending-bytes")
            writer.flush()
            assert _drain_available_bytes(reader) == b"pending-bytes"


@pytest.mark.parametrize("kind", ["nonempty", "file", "symlink", "missing-parent"])
def test_screenshot_directory_conflicts(lesson, fake_chrome, tmp_path, kind):
    output = tmp_path / "shots"
    keep = tmp_path / "keep"
    keep.write_text("preserve me")
    if kind == "nonempty":
        output.mkdir()
        keep = output / SHOT_NAMES[0]
        keep.write_text("preserve me")
    elif kind == "file":
        output = keep
    elif kind == "symlink":
        output.symlink_to(keep)
    else:
        output = output / "nested"
    with pytest.raises(cli.Failure) as caught:
        cli.preview(lesson, 0, output)
    assert caught.value.error["code"] == "screenshot_directory"
    assert keep.read_text() == "preserve me"
    assert not fake_chrome.exists()


def assert_browser_cleaned(runs, output):
    assert not output.exists() or list(output.iterdir()) == []
    assert not list(output.parent.glob(".nm-pages-shots-*"))
    for run in runs:
        stopped_preview(run["url"])
        assert not Path(run["profile"]).parent.exists()
        for pid in (run["pid"], run.get("child")):
            if pid is None:
                continue
            deadline = time.monotonic() + 3
            # An orphan reaped by init may briefly remain as a dead/zombie entry.
            while True:
                ps = subprocess.run(
                    ["/bin/ps", "-p", str(pid), "-o", "stat="],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if not ps.stdout.strip() or ps.stdout.lstrip().startswith("Z"):
                    break
                assert time.monotonic() < deadline, (
                    f"browser process {pid} still running"
                )
                time.sleep(0.025)


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("exit", "capture_failed"),
        ("timeout", "capture_timeout"),
        ("wrong-size", "capture_failed"),
        ("truncated", "capture_failed"),
        ("redirect", "capture_navigation"),
        ("late-redirect", "capture_navigation"),
    ],
)
def test_screenshot_failure_discards_first_capture_and_cleans_up(
    lesson, fake_chrome, tmp_path, monkeypatch, mode, code
):
    monkeypatch.setenv("FAKE_BROWSER_MODE", mode)
    monkeypatch.setattr(cli, "SHOT_TIMEOUT", 1.5)
    output = tmp_path / "shots"
    output.mkdir()
    with pytest.raises(cli.Failure) as caught:
        cli.preview(lesson, 0, output)
    assert caught.value.error["code"] == code
    if code == "capture_navigation":
        assert "https://example.test/not-the-preview" in str(caught.value)
    runs = browser_runs(fake_chrome)
    assert [variant(r) for r in runs] == SHOT_NAMES[:2]
    assert_browser_cleaned(runs, output)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_screenshot_cancel_kills_browser_and_child(
    lesson, fake_chrome, tmp_path, monkeypatch, sig
):
    monkeypatch.setenv("FAKE_BROWSER_MODE", "cancel")
    output = tmp_path / "shots"
    cmd = [
        sys.executable,
        str(CLI),
        "--json",
        "preview",
        str(lesson),
        "--port",
        "0",
        "--screenshots",
        str(output),
    ]
    with _preview_child(cmd) as proc:
        deadline = time.monotonic() + 8
        while True:
            if fake_chrome.exists() and '"child"' in fake_chrome.read_text():
                break
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.025)
        stdout, stderr = _stop_preview_child(proc, sig)
    assert proc.returncode == 128 + sig, stderr
    assert json.loads(stdout)["code"] == "capture_cancelled"
    runs = browser_runs(fake_chrome)
    assert [variant(r) for r in runs] == SHOT_NAMES[:2]
    assert_browser_cleaned(runs, output)


def test_check_accepts_links_that_load_and_warns_on_popups(lesson):
    index = lesson / "index.html"
    index.write_text(
        index.read_text().replace(
            "</main>",
            '<a href="?q=1">q</a><a href="./">home</a>'
            '<link rel="preconnect" href="https://fonts.gstatic.com">'
            '<a href="https://example.com" target="_blank">x</a></main>',
        )
    )
    assert errors(lesson) == []
    assert [w for w in problems(lesson, "warning") if "target=" in w]


def test_check_warns_on_links_to_the_page_through_its_file_name(lesson):
    index = lesson / "index.html"
    index.write_text(
        index.read_text().replace(
            "</main>",
            '<a href="#a">a</a><a href="./#b">b</a><a href="index.html#c">c</a>'
            '<map name="m"><area href="./index.html#d"></map><a href="?x=1#e">e</a></main>',
        )
    )
    assert errors(lesson) == []
    assert [
        w for w in problems(lesson, "warning") if "reloads the page frame" in w
    ] == [
        "'index.html#c' reloads the page frame, which stops resume in the reader; link to '#c' instead",
        "'./index.html#d' reloads the page frame, which stops resume in the reader; link to '#d' instead",
        "'?x=1#e' reloads the page frame, which stops resume in the reader; link to '#e' instead",
    ]


def test_check_mirrors_server_path_rules_for_directories_and_zips(lesson, tmp_path):
    (lesson / "a%20b.txt").write_text("x")
    (lesson / "cafe\u0301.txt").write_text("x")
    (lesson / ".env").write_text("SECRET=1")
    (lesson / "node_modules").symlink_to(tmp_path)
    report = cli.run_check(lesson)[1]["problems"]
    unsafe = {p["path"] for p in report if "not a safe bundle path" in p["message"]}
    assert unsafe == {"a%20b.txt", "cafe\u0301.txt"}
    assert [p for p in report if p["path"] == ".env" and p["level"] == "warning"]
    assert not [p for p in report if "symlink" in p["message"]]

    archive = tmp_path / "bundle.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("index.html", "<p>x</p>")
        zf.writestr("../evil.txt", "x")
        zf.writestr("a\\b.txt", "x")
    report = cli.run_check(archive)[1]["problems"]
    unsafe = {p["path"] for p in report if "not a safe bundle path" in p["message"]}
    assert unsafe == {"../evil.txt", "a\\b.txt"}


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


def test_check_rejects_cut_off_raster_covers(lesson):
    manifest = json.loads((lesson / "page.json").read_text())
    assert not [e for e in errors(lesson) if "cut off" in e]
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 64
    for name, data in (
        ("cut.png", (lesson / manifest["cover"]).read_bytes()[:-12]),
        ("cut.jpg", jpeg),
    ):
        (lesson / name).write_bytes(data)
        (lesson / "page.json").write_text(json.dumps({**manifest, "cover": name}))
        assert [e for e in errors(lesson) if "cut off" in e], errors(lesson)
    (lesson / "whole.jpg").write_bytes(jpeg + b"\xff\xd9")
    (lesson / "page.json").write_text(json.dumps({**manifest, "cover": "whole.jpg"}))
    assert not [e for e in errors(lesson) if "cut off" in e]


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


@pytest.mark.parametrize(
    ("kind", "headings"),
    [
        (
            "briefing",
            [
                "Summary",
                "Decisions",
                "Options",
                "Recommendation",
                "Risks",
                "Next steps",
            ],
        ),
        (
            "visual-review",
            [
                "Summary",
                "Decision",
                "Before and after",
                "Browser verification checklist",
            ],
        ),
    ],
)
def test_init_custom_report(tmp_path, kind, headings):
    origin = "http://127.0.0.1:1"  # init and check do not need a server
    root = tmp_path / kind
    result = run(origin, tmp_path, "init", kind, str(root))
    assert result["kind"] == kind
    assert (
        result["files"]
        == sorted(p.name for p in root.iterdir())
        == ["index.html", "page.json", "theme.css"]
    )
    assert "theme.css" in result["next"][1]
    metadata = json.loads((root / "page.json").read_text())
    assert set(metadata) == {"schema", "title", "subtitle", "kind"}
    assert metadata["kind"] == "report"

    html = (root / "index.html").read_text()
    assert '<html lang="en">' in html and 'name="viewport"' in html
    assert re.findall(r'<link rel="stylesheet" href="([^"]+)"', html) == [
        "/_kit/v2/nm-page.css",
        "theme.css",
    ]
    assert re.findall(r'<script[^>]*src="([^"]+)"', html) == ["/_kit/v2/nm-page.js"]
    assert re.findall(r"<h1>(.+)</h1>", html) == [metadata["title"]]
    assert re.findall(r"<h2[^>]*>(.+)</h2>", html) == headings
    assert re.search(
        r'<section class="decision" aria-labelledby="([^"]+)">\n<h2 id="\1">', html
    )
    theme = (root / "theme.css").read_text()
    assert "--heading-font:" in theme and "--paper:" in theme
    declarations = re.sub(r"/\*.*?\*/", "", theme, flags=re.DOTALL)
    assert len(re.findall(r":root\s*{\s*}", declarations)) == 2
    assert "@media (prefers-color-scheme: dark)" in theme
    if kind == "briefing":
        assert '<table class="text" role="table" tabindex="0">' in html
        assert re.search(r"<caption>[^<]+</caption>", html)
        assert html.count('scope="col"') == html.count('scope="row"') == 2
        assert re.search(r'id="risks">Risks</h2>\s*<ul>', html)
        assert re.search(r'id="next-steps">Next steps</h2>\s*<ol>', html)
    else:
        split = html.split('<div class="split">', 1)[1]
        figures = re.findall(r"<figure>(.*?)</figure>", split, re.DOTALL)
        assert len(figures) == 2
        for figure, label in zip(figures, ("Before.", "After."), strict=True):
            assert "<svg viewBox=" in figure and 'aria-hidden="true"' in figure
            assert f"<figcaption><strong>{label}</strong> " in figure
        checklist = re.search(
            r'id="browser-verification">[^<]+</h2>\s*<ul>(.*?)</ul>', html, re.DOTALL
        )[1]
        assert all(
            term in checklist for term in ("Chromium", "WebKit", "390", "200%", "focus")
        )

    denied = run(origin, tmp_path, "init", kind, str(root), code=2)
    assert denied["code"] == "not_empty"
    assert (root / "index.html").read_text() == html
    pending = run(origin, tmp_path, "check", str(root), code=1)
    assert len(pending["problems"]) == 2
    assert all("template text" in p["message"] for p in pending["problems"])
    checked = run(origin, tmp_path, "check", str(fill(root)))
    assert checked["ok"] and checked["files"] == 3 and checked["problems"] == []


@pytest.mark.parametrize("kind", sorted(cli.TEMPLATES))
def test_init_uses_v2_house_kit(tmp_path, kind):
    root = tmp_path / kind
    run("http://127.0.0.1:1", tmp_path, "init", kind, str(root))
    html = (root / "index.html").read_text()
    assert '<link rel="stylesheet" href="/_kit/v2/nm-page.css">' in html
    assert '<script defer src="/_kit/v2/nm-page.js"></script>' in html
    assert "/_kit/v1/nm-page" not in html
    assert errors(fill(root)) == []


def test_errors_read_message_then_fix_without_double_punctuation(origin, tmp_path):
    def stderr(*args):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(CLI), *args],
            env={**os.environ, "HOME": str(tmp_path), "no_proxy": "*"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode, proc.stdout
        return proc.stderr.strip()

    # server message: lowercased, then a period
    assert stderr("--server", origin, "show", "nope").startswith(
        "nm-pages: page not found. fix: check the page id;"
    )
    # argparse message ends with ")"; choice quoting differs across Python versions
    assert stderr("init", "nope", str(tmp_path / "x")).endswith(
        "). fix: run 'nm-pages init --help'."
    )
    assert not (tmp_path / "x").exists()
    # the CLI's own message already ends with a period
    assert stderr("--server", "bogus", "list").startswith(
        "nm-pages: invalid server origin. fix:"
    )


@pytest.mark.parametrize("kit_version", ["v1", "v2"])
def test_publish_and_update_keep_the_page_link(
    origin, tmp_path, lesson, monkeypatch, kit_version
):
    index = lesson / "index.html"
    index.write_text(index.read_text().replace("/_kit/v2/", f"/_kit/{kit_version}/"))
    monkeypatch.setenv("PATH", "")  # Publish and update need no executable on PATH.
    (lesson / ".git").mkdir()
    (lesson / ".git/config").write_text("secret")
    page = run(origin, tmp_path, "publish", str(lesson))
    assert page["title"] == json.loads((lesson / "page.json").read_text())["title"]
    assert page["file_count"] == 5  # .git is skipped

    (lesson / "notes.txt").write_text("extra")
    updated = run(origin, tmp_path, "update", page["id"], str(lesson))
    assert (updated["id"], updated["url"], updated["file_count"]) == (
        page["id"],
        page["url"],
        6,
    )

    (lesson / "index.html").write_text('<base href="./">')
    failed = run(origin, tmp_path, "update", page["id"], str(lesson), code=1)
    assert failed["code"] == "check_failed"
    assert run(origin, tmp_path, "show", page["id"])["file_count"] == 6


def test_publish_defaults_the_title_to_the_html_title_then_the_raw_file_name(
    origin, tmp_path
):
    page = tmp_path / "café notes.html"
    page.write_text("<!doctype html><title>Café notes</title><p>hello</p>")
    stdout, stderr = plain(origin, tmp_path, "publish", str(page))
    assert "Café notes" in stdout and "https://pages.test:10000" in stdout
    assert (
        "warning: index.html: missing document language; set lang on <html>" in stderr
    )
    page.write_text("<!doctype html><p>hello</p>")
    assert run(origin, tmp_path, "publish", str(page))["title"] == "café notes"


@pytest.mark.parametrize(
    "note", ["fixed", "  padded  ", "", "   ", "x" * 500, "x" * 501, "a\nb", "a\u200bb"]
)
def test_note_rule_mirrors_the_server(note):
    try:
        validate_note(note)
        server_ok = True
    except ValueError:
        server_ok = False
    try:
        cli.valid_note(note)
        cli_ok = True
    except cli.Failure:
        cli_ok = False
    assert cli_ok == server_ok


def test_history_records_note_and_author_and_explains_conflicts(
    origin, tmp_path, lesson
):
    def stderr(*args, code):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(CLI), "--server", origin, *args],
            env={**os.environ, "HOME": str(tmp_path), "no_proxy": "*"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == code, proc.stdout + proc.stderr
        return proc.stderr.strip()

    page = run(origin, tmp_path, "publish", str(lesson))["id"]
    (lesson / "notes.txt").write_text("extra")
    run(
        origin,
        tmp_path,
        "--as",
        "math-tutor",
        "update",
        page,
        str(lesson),
        "-m",
        "added notes",
    )
    [new, old] = run(origin, tmp_path, "history", page)
    assert (new["version"], new["current"], new["note"], new["published_by"]) == (
        2,
        True,
        "added notes",
        "math-tutor",
    )
    assert (old["version"], old["current"]) == (1, False)

    assert "fix: pick an earlier version" in stderr("restore", page, "2", code=4)
    assert "fix: to remove the whole page" in stderr(
        "delete-version", page, "2", code=4
    )
    assert "fix: run 'nm-pages history ID'" in stderr("restore", page, "9", code=3)
    assert stderr("update", page, str(lesson), "-m", "a\nb", code=2).startswith(
        "nm-pages: invalid note."
    )

    restored = run(origin, tmp_path, "restore", page, "1", "-m", "back")
    assert (restored["id"], restored["version"], restored["file_count"]) == (page, 3, 5)
    assert run(origin, tmp_path, "history", page)[0]["restored_from"] == 1


def plain(origin, tmp_path, *args, code=0):
    proc = subprocess.run(
        [sys.executable, "-I", "-S", str(CLI), "--server", origin, *args],
        env={**os.environ, "HOME": str(tmp_path), "no_proxy": "*"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == code, proc.stdout + proc.stderr
    return proc.stdout, proc.stderr.strip()


def add_note(origin, page_id, body, **anchor):
    req = Request(
        f"{origin}/artifacts/api/page-notes",
        json.dumps({"page_id": page_id, "body": body} | anchor).encode(),
        {"Content-Type": "application/json"},
    )
    with urlopen(req, timeout=10) as response:
        return json.loads(response.read())["id"]


def test_agent_loop_reads_notes_and_update_resolves_them(origin, tmp_path, lesson):
    page = run(origin, tmp_path, "publish", str(lesson))["id"]
    other = run(origin, tmp_path, "publish", str(lesson))["id"]
    first = add_note(origin, page, "the proof skips a step\nsee line 3\nand 4")
    second = add_note(origin, page, "typo", section="proof", media="clip", at=72.5)
    stray = add_note(origin, other, "elsewhere", media="clip", at=3)
    long = add_note(origin, page, "later", media="clip", at=3723)

    feed = run(origin, tmp_path, "notes", "--open", "--after", "0", "--json")
    assert [n["id"] for n in feed["notes"]] == [first, second, stray, long]
    assert (feed["next_after"], feed["has_more"]) == (long, False)
    assert (
        run(origin, tmp_path, "notes", page, "--after", str(first))["notes"][0]["id"]
        == second
    )

    updated = run(
        origin,
        tmp_path,
        "--as",
        "math-tutor",
        "update",
        page,
        str(lesson),
        "--resolves",
        str(first),
        "--resolves",
        str(first),
    )
    assert (updated["version"], updated["resolved_notes"]) == (2, [first])
    [note] = run(origin, tmp_path, "notes", page, "--after", "0")["notes"][:1]
    assert (note["resolved_version"], note["resolved_by"]) == (2, "math-tutor")
    assert [n["id"] for n in run(origin, tmp_path, "notes", "--open")["notes"]] == [
        second,
        stray,
        long,
    ]

    lines = plain(origin, tmp_path, "notes", page)[0].splitlines()
    assert lines[1].split() == [
        str(first), page, "v1", "-", "resolved", "in", "v2", "-", "now", "the", "proof",
        "skips", "a", "step", "(+2", "lines)",
    ]  # fmt: skip
    assert lines[2].split() == [
        str(second), page, "v1", "#proof", "clip", "@", "1:12", "open", "-", "now",
        "typo",
    ]  # fmt: skip
    assert "clip @ 1:02:03" in lines[3]
    assert lines[-1] == f"next_after {long}"
    assert "clip @ 0:03" in plain(origin, tmp_path, "notes", other)[0]


def test_notes_follows_has_more_and_reports_a_reset(
    origin, tmp_path, lesson, monkeypatch
):
    page = run(origin, tmp_path, "publish", str(lesson))["id"]
    ids = [add_note(origin, page, f"n{i}") for i in range(3)]
    monkeypatch.setattr(cli, "NOTES_PAGE", 1)
    feed = cli.notes_feed(origin, None, False, 0)
    assert [n["id"] for n in feed["notes"]] == ids
    assert (feed["next_after"], feed["has_more"]) == (ids[-1], False)

    def stuck(base, method, path, **kwargs):
        calls.append(path)
        assert len(calls) < 5, "the feed asked for the same page again and again"
        return {"notes": [], "next_after": 0, "has_more": True, "reset_required": False}

    calls = []
    with monkeypatch.context() as patch:
        patch.setattr(cli, "request", stuck)
        with pytest.raises(cli.Failure) as failed:
            cli.notes_feed(origin, None, False, 0)
    assert (failed.value.exit_code, failed.value.error["code"]) == (6, "stuck_cursor")

    reset = run(origin, tmp_path, "notes", "--after", str(ids[-1] + 1), code=4)
    assert (reset["code"], reset["next_after"]) == ("reset_required", 0)
    assert plain(origin, tmp_path, "notes", "--after", "9", code=4)[1].endswith(
        "fix: forget the note ids you kept and run 'nm-pages notes --after 0'."
    )


def test_update_resolves_partial_failure_keeps_the_update_and_names_the_fix(
    origin, tmp_path, lesson, monkeypatch, capsys
):
    page = run(origin, tmp_path, "publish", str(lesson))["id"]
    kept, gone = add_note(origin, page, "a"), add_note(origin, page, "b")
    resolve = cli.resolve_note

    def deleted_meanwhile(base, page_id, n, version, author):
        if n == gone:  # another client deletes it after the ownership check
            req = Request(f"{origin}/artifacts/api/page-notes/{n}", method="DELETE")
            urlopen(req, timeout=10).close()
        return resolve(base, page_id, n, version, author)

    monkeypatch.setattr(cli, "resolve_note", deleted_meanwhile)
    argv = ["nm-pages", "--server", origin, "--as", "math tutor", "update", page]
    argv.append(str(lesson))
    monkeypatch.setattr(
        sys, "argv", [*argv, "--resolves", str(kept), "--resolves", str(gone)]
    )
    assert cli.main() == 1
    line = capsys.readouterr().err.splitlines()[-1]  # after the stub warning
    detail, command = line.split(" fix: run ", 1)
    assert shlex.split(command) == [
        "nm-pages", "--as", "math tutor", "resolve", page, str(gone), "--version", "2",
    ]  # fmt: skip
    assert detail == (
        f"nm-pages: updated {page} to v2, but note {gone} did not resolve "
        f"(note {gone} not found)."
    )
    assert [v["version"] for v in run(origin, tmp_path, "history", page)] == [2, 1]
    [note] = run(origin, tmp_path, "notes", page)["notes"]
    assert (note["id"], note["resolved_version"]) == (kept, 2)


@pytest.mark.parametrize(
    "args",
    [
        ["resolve", "p", "abc"],
        ["resolve", "p", "0"],
        ["resolve", "p", "1", "--version", "0"],
        ["notes", "--after", "-1"],
        ["notes", "--after", "x"],
        ["update", "p", ".", "--resolves", "0"],
    ],
)
def test_note_arguments_are_checked_before_any_request(tmp_path, args):
    failed = run("http://127.0.0.1:9", tmp_path, *args, code=2)
    assert failed["code"] == "usage"


@pytest.mark.parametrize("command", ["notes", "resolve", "update"])
def test_note_commands_name_an_unknown_page(origin, tmp_path, lesson, command):
    page = run(origin, tmp_path, "publish", str(lesson))["id"]
    note = str(add_note(origin, page, "typo"))
    suffix = {
        "notes": [],
        "resolve": [note],
        "update": [str(lesson), "--resolves", note],
    }
    _, err = plain(origin, tmp_path, command, "nope", *suffix[command], code=3)
    assert err.splitlines()[-1] == (
        "nm-pages: page nope not found. fix: check the page id; run 'nm-pages list'."
    )
    assert run(origin, tmp_path, command, "nope", *suffix[command], code=3) == {
        "ok": False,
        "status": 404,
        "code": "page_not_found",
        "detail": "page nope not found.",
    }


@pytest.mark.parametrize("command", ["resolve", "update"])
def test_resolve_commands_name_a_missing_note(origin, tmp_path, lesson, command):
    page = run(origin, tmp_path, "publish", str(lesson))["id"]
    suffix = [str(lesson), "--resolves"] if command == "update" else []
    _, err = plain(origin, tmp_path, command, page, *suffix, "999", code=3)
    assert err.splitlines()[-1] == (
        f"nm-pages: note 999 not found. fix: run 'nm-pages notes {page}' "
        "for its note ids and versions."
    )
    assert len(run(origin, tmp_path, "history", page)) == 1


@pytest.mark.parametrize("command", ["resolve", "update"])
def test_resolve_commands_refuse_another_pages_note(origin, tmp_path, lesson, command):
    page = run(origin, tmp_path, "publish", str(lesson))["id"]
    other = run(origin, tmp_path, "publish", str(lesson))["id"]
    note = add_note(origin, other, "elsewhere")
    suffix = [str(lesson), "--resolves"] if command == "update" else []
    _, err = plain(origin, tmp_path, command, page, *suffix, str(note), code=4)
    assert err.splitlines()[-1] == (
        f"nm-pages: note {note} is not on page {page}. "
        f"fix: run 'nm-pages notes {page}' for its note ids and versions."
    )
    [kept] = run(origin, tmp_path, "notes", other)["notes"]
    assert kept["status"] == "open"
    assert len(run(origin, tmp_path, "history", page)) == 1


def test_update_resolves_reports_all_bad_ids_before_upload(origin, tmp_path, lesson):
    page = run(origin, tmp_path, "publish", str(lesson))["id"]
    other = run(origin, tmp_path, "publish", str(lesson))["id"]
    own = add_note(origin, page, "here")
    stray = add_note(origin, other, "elsewhere")
    args = [
        arg for n in (999, stray, own, 998, stray) for arg in ("--resolves", str(n))
    ]
    failed = run(origin, tmp_path, "update", page, str(lesson), *args, code=3)
    assert (
        failed["detail"]
        == f"notes 999, 998 not found; note {stray} is not on page {page}."
    )
    assert len(run(origin, tmp_path, "history", page)) == 1
    [kept] = run(origin, tmp_path, "notes", page)["notes"]
    assert kept["status"] == "open"
