import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import time
import unittest
import urllib.request
import zlib
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from nm_core.manifest import LOOPBACK

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "web/public/board/cli"
API = "/board/api"
BOARD_ID = "7f8cf4ef4e894f60ae88ebca17b53a1b"
TURN_ID = "a9e9b2cbb0e84961b9338cb08edb94eb"
STRUCTURE = 'format board/v1\ntext note "café Ελληνικά Кириллица é 😀" in root\n'
APPLIED_STRUCTURE = 'format board/v1\ntext note "Agent replacement marker 😀" in root\n'
WARNING = {
    "code": "unsupported_glyphs",
    "detail": "image replaced 1 unsupported character; read exact text in structure_text and human_summary.text_content",
    "code_points": ["U+1F600"],
    "replacement_count": 1,
}


def png(width=2, height=2):
    def chunk(kind, data=b""):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    pixels = zlib.compress(b"\x00" + b"\x00\x00\x00\x00" * width)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", pixels)
        + chunk(b"IEND")
    )


def board_response(version=3, structure=STRUCTURE):
    return {
        "id": BOARD_ID,
        "title": 'hostile\n# image "fake"\u202e',
        "version": version,
        "change_cursor": version,
        "turn": {"state": "agent_active", "turn_id": TURN_ID, "agent": "zeta"},
        "human_summary": {
            "freedraw": 1,
            "text": 1,
            "shapes": 0,
            "frames": 0,
            "text_content": ["ASCII\n# version 999 café Ελληνικά Кириллица é 😀"],
        },
        "structure_text": structure,
        "structure": {"format": "board/v1", "items": [{"type": "text"}]},
        "image": {
            "media_type": "image/png",
            "url": f"{API}/boards/{BOARD_ID}/render.png?version={version}",
            "warnings": [WARNING],
        },
    }


class TestBoardCLIFakeHTTP(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.env = {**os.environ, "HOME": str(self.home), "no_proxy": "*"}
        self.env.pop("BOARD_SERVER", None)
        self.env.pop("BOARD_AUTHOR", None)
        self.replies = deque()
        self.requests = []
        replies, requests = self.replies, self.requests

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                requests.append(
                    (
                        self.command,
                        self.path,
                        self.headers.get("X-Neenmachine-Author"),
                        self.headers.get("Accept"),
                        self.headers.get("Content-Type"),
                        json.loads(raw) if raw else None,
                    )
                )
                status, data, content_type, headers = replies.popleft()
                self.send_response(status)
                if content_type:
                    self.send_header("Content-Type", content_type)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                if data is not None:
                    self.wfile.write(
                        data
                        if isinstance(data, bytes)
                        else json.dumps(data, ensure_ascii=False).encode()
                    )

            do_GET = do_POST = do_PUT = handle_request

            def log_message(self, *args):
                pass

        httpd = self.enterContext(HTTPServer((LOOPBACK, 0), Handler))
        self.url = f"http://{LOOPBACK}:{httpd.server_port}"
        worker = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(httpd.shutdown)
        self.addCleanup(self.assertFalse, self.replies)
        self.addCleanup(self.assertFalse, self.requests)

    def board(self, *args, flags=None, stdin=None, env=None):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                str(CLI),
                *(flags if flags is not None else ["--server", self.url, "--json"]),
                *args,
            ],
            check=False,
            env={**self.env, **(env or {})},
            cwd=self.home,
            capture_output=True,
            input=stdin,
            timeout=20,
        )

    def reply(self, status, data, content_type="application/json", *, headers=None):
        self.replies.append((status, data, content_type, headers or {}))

    def expect(
        self, method, path, *, author=None, accept="application/json", body=None
    ):
        self.assertEqual(
            self.requests.pop(0),
            (
                method,
                path,
                author,
                accept,
                "application/json" if body is not None else None,
                body,
            ),
        )

    def value(self, process, status=0):
        self.assertEqual(
            (process.returncode, process.stderr), (status, b""), process.stdout
        )
        return json.loads(process.stdout)

    def test_command_request_table_and_exact_utf8_apply(self):
        table = [
            (
                ("list", "--limit", "2", "--offset", "1"),
                "GET",
                f"{API}/boards?limit=2&offset=1",
                None,
                None,
            ),
            (
                ("history", BOARD_ID, "--limit", "3", "--before", "9"),
                "GET",
                f"{API}/boards/{BOARD_ID}/history?limit=3&before=9",
                None,
                None,
            ),
            (
                ("claim", BOARD_ID, "--version", "3", "--turn", TURN_ID),
                "POST",
                f"{API}/boards/{BOARD_ID}/turns/{TURN_ID}/claim",
                "zeta",
                {"version": 3},
            ),
            (
                (
                    "finish",
                    BOARD_ID,
                    "--version",
                    "4",
                    "--turn",
                    TURN_ID,
                    "--summary",
                    "done",
                ),
                "POST",
                f"{API}/boards/{BOARD_ID}/turns/{TURN_ID}/finish",
                "zeta",
                {"version": 4, "summary": "done"},
            ),
        ]
        for arguments, method, path, actor, body in table:
            result = (
                {"items": []} if arguments[0] in {"list", "history"} else {"version": 4}
            )
            self.reply(200, result)
            flags = ["--server", self.url, "--json"] + (
                ["--as", "zeta"] if actor else []
            )
            self.assertEqual(self.value(self.board(*arguments, flags=flags)), result)
            self.expect(method, path, author=actor, body=body)

        source = self.home / "input.board"
        source.write_bytes(STRUCTURE.encode("utf-8"))
        self.reply(200, board_response(5))
        self.reply(200, png(), "image/png", headers={"ETag": '"board-5-png-v1"'})
        result = self.value(
            self.board(
                "apply",
                BOARD_ID,
                "--version",
                "4",
                "--turn",
                TURN_ID,
                "--file",
                str(source),
                "--summary",
                "multilingual",
                "--image",
                str(self.home / "applied.png"),
                flags=["--server", self.url, "--json", "--as", "zeta"],
            )
        )
        self.assertEqual(result["structure_text"], STRUCTURE)
        self.assertEqual(Path(result["image_path"]).read_bytes(), png())
        self.expect(
            "PUT",
            f"{API}/boards/{BOARD_ID}/structure",
            author="zeta",
            body={
                "version": 4,
                "turn_id": TURN_ID,
                "structure_text": STRUCTURE,
                "summary": "multilingual",
            },
        )
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/render.png?version=5",
            author="zeta",
            accept="image/png",
        )

        human_result = board_response(5)
        human_result["structure"]["items"] = [
            {"kind": "container"},
            {"kind": "node"},
            {"kind": "text"},
            {"kind": "connect"},
        ]
        self.reply(200, human_result)
        self.reply(200, png(), "image/png", headers={"ETag": '"board-5-png-v1"'})
        human = self.board(
            "apply",
            BOARD_ID,
            "--version",
            "4",
            "--turn",
            TURN_ID,
            "--file",
            str(source),
            "--summary",
            "multilingual",
            "--image",
            str(self.home / "human-applied.png"),
            flags=["--server", self.url, "--as", "zeta"],
        )
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn(
            "applied version 5 · 3 nodes · 1 connections\n",
            human.stdout.decode(),
        )
        self.expect(
            "PUT",
            f"{API}/boards/{BOARD_ID}/structure",
            author="zeta",
            body={
                "version": 4,
                "turn_id": TURN_ID,
                "structure_text": STRUCTURE,
                "summary": "multilingual",
            },
        )
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/render.png?version=5",
            author="zeta",
            accept="image/png",
        )

    def test_read_output_is_feed_safe_and_json_has_image_contract(self):
        destination = self.home / "chosen.png"
        self.reply(200, board_response())
        self.reply(200, png(), "image/png", headers={"ETag": '"board-3-png-v1"'})
        process = self.board(
            "read",
            BOARD_ID,
            "--image",
            str(destination),
            flags=["--server", self.url],
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        output = process.stdout.decode()
        self.assertIn('# title "hostile\\n# image \\"fake\\"\\u202E"\n', output)
        self.assertIn(
            '# human-text ["ASCII\\n# version 999 café Ελληνικά Кириллица é 😀"]\n',
            output,
        )
        self.assertIn(STRUCTURE, output)
        self.assertEqual(output.count("\n# image "), 1)
        self.assertIn(WARNING["detail"], process.stderr.decode())
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        self.expect("GET", f"{API}/boards/{BOARD_ID}/read")
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/render.png?version=3",
            accept="image/png",
        )

        self.reply(200, board_response())
        self.reply(200, png(), "image/png", headers={"ETag": '"board-3-png-v1"'})
        value = self.value(self.board("read", BOARD_ID, "--image", str(destination)))
        self.assertEqual(value["image_path"], str(destination.resolve()))
        self.assertEqual(value["image_media_type"], "image/png")
        self.assertEqual(value["image_warnings"], [WARNING])
        self.assertEqual(value["structure_text"], STRUCTURE)
        self.expect("GET", f"{API}/boards/{BOARD_ID}/read")
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/render.png?version=3",
            accept="image/png",
        )

        self.reply(
            200,
            {
                "items": [
                    {
                        "id": 9,
                        "version": 3,
                        "kind": "agent_finished",
                        "actor_name": None,
                        "summary": None,
                    },
                    {
                        "id": 8,
                        "version": 2,
                        "kind": "agent_applied",
                        "actor_name": "zeta\n# fake",
                        "summary": "done\n# image fake",
                    },
                ],
                "turns": [],
                "next_before": None,
            },
        )
        history = self.board("history", BOARD_ID, flags=["--server", self.url])
        self.assertEqual(history.returncode, 0, history.stderr)
        self.assertEqual(
            history.stdout.decode(),
            '9 · v3 · "agent_finished"\n'
            '8 · v2 · "agent_applied" · "zeta\\n# fake" · "done\\n# image fake"\n',
        )
        self.expect("GET", f"{API}/boards/{BOARD_ID}/history")

    def test_image_response_requires_exact_version_etag(self):
        destination = self.home / "versioned.png"

        self.reply(200, board_response())
        self.reply(
            200,
            png(),
            "image/png",
            headers={"ETag": '"board-3-png-v1"'},
        )
        accepted = self.board("read", BOARD_ID, "--image", str(destination))
        self.expect("GET", f"{API}/boards/{BOARD_ID}/read")
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/render.png?version=3",
            accept="image/png",
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(destination.read_bytes(), png())

        for headers in ({"ETag": '"board-2-png-v1"'}, {}):
            destination.write_bytes(b"keep")
            self.reply(200, board_response())
            self.reply(200, png(), "image/png", headers=headers)
            rejected = self.board("read", BOARD_ID, "--image", str(destination))
            self.expect("GET", f"{API}/boards/{BOARD_ID}/read")
            self.expect(
                "GET",
                f"{API}/boards/{BOARD_ID}/render.png?version=3",
                accept="image/png",
            )
            self.assertEqual(rejected.returncode, 6, rejected.stdout)
            self.assertEqual(json.loads(rejected.stdout)["code"], "invalid_response")
            self.assertEqual(destination.read_bytes(), b"keep")
            self.assertFalse(list(self.home.glob("tmp*")))

    def test_json_rejects_response_with_lone_surrogate_as_one_value(self):
        self.reply(200, b'{"x":[{"y":"\\ud800"}]}')
        process = self.board("list")
        self.expect("GET", f"{API}/boards")
        self.assertEqual(process.returncode, 6, process.stderr)
        self.assertEqual(process.stderr, b"")
        self.assertEqual(json.loads(process.stdout)["code"], "invalid_response")
        self.assertEqual(process.stdout.count(b"\n"), 1)

    def test_config_validation_errors_and_atomic_image_failure(self):
        configured = self.value(self.board("configure", self.url, flags=["--json"]))
        config = self.home / ".config/board/config.json"
        self.assertEqual(configured, {"configured": self.url})
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)

        missing_author = self.board(
            "claim",
            BOARD_ID,
            "--version",
            "1",
            "--turn",
            TURN_ID,
            flags=["--server", self.url, "--json"],
        )
        self.assertEqual(
            (missing_author.returncode, json.loads(missing_author.stdout)["code"]),
            (2, "missing_author"),
        )

        config.write_text(
            json.dumps({"server": self.url, "author": "configured-agent"}),
            encoding="utf-8",
        )
        config.chmod(0o600)
        self.reply(200, {"id": BOARD_ID, "version": 2})
        configured_author = self.board(
            "claim",
            BOARD_ID,
            "--version",
            "1",
            "--turn",
            TURN_ID,
            flags=["--json"],
        )
        self.assertEqual(configured_author.returncode, 0, configured_author.stderr)
        self.expect(
            "POST",
            f"{API}/boards/{BOARD_ID}/turns/{TURN_ID}/claim",
            author="configured-agent",
            body={"version": 1},
        )
        self.value(self.board("configure", self.url, flags=["--json"]))
        self.assertEqual(json.loads(config.read_text())["author"], "configured-agent")

        invalid_utf8 = self.home / "invalid.board"
        invalid_utf8.write_bytes(b"format board/v1\n\xff")
        invalid_file = self.board(
            "apply",
            BOARD_ID,
            "--version",
            "1",
            "--turn",
            TURN_ID,
            "--file",
            str(invalid_utf8),
            "--summary",
            "x",
            flags=["--server", self.url, "--json", "--as", "zeta"],
        )
        self.assertEqual(
            (invalid_file.returncode, json.loads(invalid_file.stdout)["code"]),
            (2, "invalid_structure_file"),
        )

        oversized = self.home / "large.board"
        oversized.write_bytes(b"x" * (256 * 1024 + 1))
        too_large = self.board(
            "apply",
            BOARD_ID,
            "--version",
            "1",
            "--turn",
            TURN_ID,
            "--file",
            str(oversized),
            "--summary",
            "x",
            flags=["--server", self.url, "--json", "--as", "zeta"],
        )
        self.assertEqual(
            (too_large.returncode, json.loads(too_large.stdout)["code"]),
            (2, "structure_too_large"),
        )

        destination = self.home / "keep.png"
        destination.write_bytes(b"keep")
        self.reply(200, board_response())
        self.reply(200, b"not png", "image/png", headers={"ETag": '"board-3-png-v1"'})
        invalid = self.board("read", BOARD_ID, "--image", str(destination))
        self.assertEqual(
            (invalid.returncode, json.loads(invalid.stdout)["code"]),
            (6, "invalid_response"),
        )
        self.assertEqual(destination.read_bytes(), b"keep")
        self.assertFalse(list(self.home.glob("tmp*")))
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/read",
            author="configured-agent",
        )
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/render.png?version=3",
            author="configured-agent",
            accept="image/png",
        )

        destination.write_bytes(b"keep")
        self.reply(200, board_response())
        self.reply(
            200,
            png(),
            "image/png; charset=binary",
            headers={"ETag": '"board-3-png-v1"'},
        )
        wrong_media = self.board("read", BOARD_ID, "--image", str(destination))
        self.assertEqual(
            (wrong_media.returncode, json.loads(wrong_media.stdout)["code"]),
            (6, "invalid_response"),
        )
        self.assertEqual(destination.read_bytes(), b"keep")
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/read",
            author="configured-agent",
        )
        self.expect(
            "GET",
            f"{API}/boards/{BOARD_ID}/render.png?version=3",
            author="configured-agent",
            accept="image/png",
        )

    def test_error_exit_table_location_and_redirect_refusal(self):
        for status, code, expected in (
            (422, "invalid_structure", 1),
            (404, "board_not_found", 3),
            (409, "stale_version", 4),
            (403, "turn_owned_by_other_agent", 5),
            (503, "render_unavailable", 6),
        ):
            body = {"code": code, "detail": "failed"}
            if status == 422:
                body["location"] = {"line": 4, "column": 19, "byte_offset": 103}
            self.reply(status, body)
            process = self.board("read", BOARD_ID)
            value = json.loads(process.stdout)
            self.assertEqual((process.returncode, value["code"]), (expected, code))
            if status == 422:
                self.assertEqual(value["location"], body["location"])
            self.expect("GET", f"{API}/boards/{BOARD_ID}/read")

        self.reply(302, None, "text/plain")
        redirected = self.board("list")
        self.assertEqual(
            (redirected.returncode, json.loads(redirected.stdout)["code"]),
            (6, "invalid_response"),
        )
        self.expect("GET", f"{API}/boards")


class TestBoardCLIRealService(unittest.TestCase):
    def test_read_claim_apply_finish_and_png_round_trip(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        data = home / "data"
        with socket.socket() as sock:
            sock.bind((LOOPBACK, 0))
            port = sock.getsockname()[1]
        url = f"http://{LOOPBACK}:{port}"
        env = {
            **os.environ,
            "HOME": str(home),
            "NM_DATA_DIR": str(data),
            "no_proxy": "*",
        }
        font = (
            ROOT
            / "services/board/src/nm_svc_board/assets/fonts/NotoSans-Regular-v2.015.ttf"
        )
        warm = subprocess.run(
            [shutil.which("bun"), "web/src/boardRasterCli.ts"],
            cwd=ROOT,
            env={"PATH": os.environ.get("PATH", "")},
            input=json.dumps(
                {"elements": [], "font_path": str(font), "scale": 2}
            ).encode(),
            capture_output=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(warm.returncode, 0, warm.stderr)
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "nm_svc_board.app:app",
                "--host",
                LOOPBACK,
                "--port",
                str(port),
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.terminate)
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"{url}/board/healthz", timeout=0.2):
                    break
            except OSError:
                if process.poll() is not None:
                    self.fail("board service exited before becoming healthy")
                time.sleep(0.02)
        else:
            self.fail("board service did not become healthy")

        def request(method, path, body=None):
            raw = (
                None if body is None else json.dumps(body, ensure_ascii=False).encode()
            )
            value = urllib.request.Request(
                url + path,
                data=raw,
                method=method,
                headers={"Content-Type": "application/json"} if raw else {},
            )
            with urllib.request.urlopen(value, timeout=20) as response:
                return json.load(response)

        created = request("POST", f"{API}/boards", {"title": "agent image proof"})
        human_text = "ASCII line 1\nline 2 café Ελληνικά Кириллица é 😀"
        human = request(
            "PUT",
            f"{API}/boards/{created['id']}/human",
            {
                "version": 1,
                "elements": [
                    {
                        "id": "stroke",
                        "type": "freedraw",
                        "x": 20,
                        "y": 20,
                        "width": 180,
                        "height": 80,
                        "angle": 0,
                        "strokeColor": "#1f2023",
                        "backgroundColor": "transparent",
                        "fillStyle": "solid",
                        "strokeWidth": 2,
                        "strokeStyle": "solid",
                        "roughness": 1,
                        "opacity": 100,
                        "seed": 123,
                        "points": [[0, 0], [40, 50], [100, 10], [180, 80]],
                        "pressures": [],
                        "simulatePressure": True,
                        "groupIds": [],
                        "frameId": None,
                        "roundness": None,
                        "boundElements": [],
                        "locked": False,
                        "lastCommittedPoint": None,
                    },
                    {
                        "id": "human-label",
                        "type": "text",
                        "x": 20,
                        "y": 120,
                        "width": 430,
                        "height": 60,
                        "angle": 0,
                        "strokeColor": "#1f2023",
                        "backgroundColor": "transparent",
                        "fillStyle": "solid",
                        "strokeWidth": 1,
                        "strokeStyle": "solid",
                        "roughness": 1,
                        "opacity": 100,
                        "seed": 124,
                        "groupIds": [],
                        "frameId": None,
                        "roundness": None,
                        "boundElements": [],
                        "locked": False,
                        "fontSize": 20,
                        "fontFamily": 5,
                        "text": human_text,
                        "textAlign": "left",
                        "verticalAlign": "top",
                        "containerId": None,
                        "originalText": human_text,
                        "autoResize": True,
                        "lineHeight": 1.25,
                    },
                ],
            },
        )
        handed = request(
            "POST",
            f"{API}/boards/{created['id']}/handoff",
            {"version": human["version"]},
        )
        turn = handed["turn"]["turn_id"]

        def cli(*args):
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    str(CLI),
                    "--server",
                    url,
                    "--json",
                    "--as",
                    "zeta",
                    *args,
                ],
                check=False,
                cwd=home,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                (completed.returncode, completed.stderr), (0, ""), completed.stdout
            )
            return json.loads(completed.stdout)

        first_path = home / "read.png"
        first = cli("read", created["id"], "--image", str(first_path))
        self.assertEqual(first["human_summary"]["text_content"], [human_text])
        self.assertEqual(first["structure_text"], "format board/v1\n")
        self.assertEqual(first["image_warnings"], [WARNING])
        self.assertEqual(first_path.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

        claimed = cli(
            "claim", created["id"], "--version", str(first["version"]), "--turn", turn
        )
        source = home / "replacement.board"
        source.write_text(APPLIED_STRUCTURE, encoding="utf-8", newline="")
        second_path = home / "applied.png"
        applied = cli(
            "apply",
            created["id"],
            "--version",
            str(claimed["version"]),
            "--turn",
            turn,
            "--file",
            str(source),
            "--summary",
            "added multilingual note",
            "--image",
            str(second_path),
        )
        self.assertEqual(applied["structure_text"], APPLIED_STRUCTURE)
        self.assertEqual(
            applied["image_warnings"],
            [
                {
                    **WARNING,
                    "detail": WARNING["detail"].replace(
                        "1 unsupported character", "2 unsupported characters"
                    ),
                    "replacement_count": 2,
                }
            ],
        )
        self.assertEqual(second_path.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        finished = cli(
            "finish",
            created["id"],
            "--version",
            str(applied["version"]),
            "--turn",
            turn,
            "--summary",
            "done",
        )
        self.assertEqual(finished["turn"]["state"], "human")
