import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
import unittest
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from nm_core.manifest import LOOPBACK, discover
from nm_platform.render import caddyfile

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "web/public/tasks/cli"
API = "/tasks/api"
PROJECT = {"key": "NM", "name": "Machine", "version": 7, "archived": False}
TICKET = {
    "key": "NM-12",
    "title": "Ship tracker",
    "status": "todo",
    "priority": "high",
    "version": 3,
    "labels": ["keep", "old"],
    "links": [
        {"url": "/artifacts", "title": "Keep this title"},
        {"url": "https://example.test/old", "title": "Old"},
    ],
}
STAMP = "2026-12-01T12:00:00.123456Z"
DOC = {"id": "a" * 32, "title": "Architecture", "body": "# Plan\n", "updated_at": STAMP}
ARC = {
    "id": "c" * 32,
    "title": "Host Achilles",
    "description": "Plan",
    "status": "active",
    "version": 2,
    "progress": {"done": 1, "total": 3},
}


def batch(root_type, key, title):
    """A trash batch as DELETE returns it, and what tk prints for it."""
    entry = {
        "id": "e" * 32,
        "root_type": root_type,
        "root_id": "f" * 32,
        "deleted_at": STAMP,
        "deleted_by": {"name": "zeta", "login": None},
        "title": title,
        "key": key,
        "project": {"id": "1" * 32, "key": "NM", "name": "Machine"},
        "counts": {"arcs": 0, "tickets": 0, "docs": 0},
    }
    return entry, {**entry, "restore": f"tk trash restore {'e' * 32}"}


COMMENT = {
    "id": "b" * 32,
    "author": {"name": "zeta", "login": None},
    "body": "review passed",
    "created_at": STAMP,
}

VIEW = {
    "id": "d" * 32,
    "name": "NM / urgent",
    "filter": {"project": "NM", "status": ["todo"], "q": "a b"},
    "query": "project=NM&status=todo&q=a+b",
    "url": "/tasks?view=tickets&project=NM&status=todo&q=a+b",
    "version": 4,
}


def page(*items):
    return {"items": list(items), "total": len(items), "limit": 50, "offset": 0}


def tickets(*items, next_cursor=None):
    return {
        "items": list(items),
        "next_cursor": next_cursor,
        "has_more": bool(next_cursor),
    }


class TestCLI(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.env = {**os.environ, "HOME": str(self.home), "no_proxy": "*"}
        for key in ("TK_SERVER", "TK_AUTHOR"):
            self.env.pop(key, None)
        self.config = self.home / ".config/tk/config.json"
        self.replies = deque()
        self.requests = []
        replies, requests = self.replies, self.requests

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                parsed = json.loads(raw) if raw else None
                requests.append(
                    (
                        self.command,
                        self.path,
                        self.headers.get("X-Neenmachine-Author"),
                        self.headers.get("Content-Type"),
                        parsed,
                    )
                )
                status, data = replies.popleft() if replies else (500, None)
                if status is None:
                    return  # Simulate a transport failure before any HTTP response.
                self.send_response(status)
                if data is not None:
                    self.send_header("Content-Type", "application/json")
                self.end_headers()
                if data is not None:
                    self.wfile.write(
                        data if isinstance(data, bytes) else json.dumps(data).encode()
                    )

            do_GET = do_POST = do_PATCH = do_DELETE = handle_request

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

    def tk(self, *args, flags=None, stdin="", env=None, script=CLI):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                str(script),
                *(
                    flags
                    if flags is not None
                    else ["--server", self.url, "--json", "--as", "zeta"]
                ),
                *args,
            ],
            check=False,
            env={**self.env, **(env or {})},
            cwd=self.home,
            capture_output=True,
            input=stdin,
            text=True,
            timeout=5,
        )

    def expect(self, method, path, *, author=None, body=None):
        self.assertTrue(self.requests, f"missing {method} {path}")
        self.assertEqual(
            self.requests.pop(0),
            (
                method,
                API + path,
                author,
                "application/json" if body is not None else None,
                body,
            ),
        )

    def json_result(self, proc, status=0):
        self.assertEqual((proc.returncode, proc.stderr), (status, ""), proc.stdout)
        return json.loads(proc.stdout)

    def test_project_crud_archive_and_confirmation(self):
        self.replies.extend([(201, PROJECT), (200, page(PROJECT)), (200, PROJECT)])
        self.assertEqual(
            self.json_result(
                self.tk("project", "create", "nm", "Machine", "--description", "hello")
            ),
            PROJECT,
        )
        self.expect(
            "POST",
            "/projects",
            author="zeta",
            body={"key": "NM", "name": "Machine", "description": "hello"},
        )
        self.assertEqual(
            self.json_result(
                self.tk(
                    "project",
                    "list",
                    "--all",
                    "--search",
                    "home lab",
                    "--limit",
                    "2",
                    "--offset",
                    "1",
                )
            ),
            page(PROJECT),
        )
        self.expect("GET", "/projects?limit=2&offset=1&q=home+lab&archived=all")
        self.assertEqual(self.json_result(self.tk("project", "show", "NM")), PROJECT)
        self.expect("GET", "/projects/NM")
        for i, (command, flags, body) in enumerate(
            [
                ("edit", ["--name", "New"], {"name": "New"}),
                ("archive", [], {"archived": True}),
                ("unarchive", [], {"archived": False}),
            ],
            7,
        ):
            current = {**PROJECT, "version": i}
            changed = {**current, **body, "version": i + 1}
            self.replies.extend([(200, current), (200, changed)])
            self.assertEqual(
                self.json_result(self.tk("project", command, "NM", *flags)), changed
            )
            self.expect("GET", "/projects/NM")
            self.expect(
                "PATCH", "/projects/NM", author="zeta", body={"version": i, **body}
            )
        refusal = self.tk("project", "delete", "NM", flags=["--server", self.url])
        self.assertEqual((refusal.returncode, refusal.stdout), (2, ""))
        self.assertIn("--yes", refusal.stderr)
        self.assertIn("fix:", refusal.stderr)
        self.assertFalse(self.requests)
        trashed, printed = batch("project", "NM", "Machine")
        self.replies.extend([(200, {**PROJECT, "version": 10}), (200, trashed)])
        self.assertEqual(
            self.json_result(self.tk("project", "delete", "NM", "--yes")), printed
        )
        self.expect("GET", "/projects/NM")
        self.expect("DELETE", "/projects/NM?version=10", author="zeta")

    def test_ticket_commands_and_exact_array_replacement(self):
        md = self.home / "plan.md"
        md.write_bytes("# Plan\r\n\nπ\n".encode())
        self.replies.extend([(201, TICKET), (200, tickets(TICKET))])
        self.assertEqual(
            self.json_result(
                self.tk(
                    "ticket",
                    "create",
                    "NM",
                    "Ship tracker",
                    "--status",
                    "todo",
                    "--priority",
                    "high",
                    "--label",
                    "keep",
                    "--label",
                    "old",
                    "--link",
                    "/artifacts",
                    "--body-file",
                    str(md),
                )
            ),
            TICKET,
        )
        self.expect(
            "POST",
            "/projects/NM/tickets",
            author="zeta",
            body={
                "title": "Ship tracker",
                "status": "todo",
                "priority": "high",
                "labels": ["keep", "old"],
                "links": [{"url": "/artifacts"}],
                "body": "# Plan\r\n\nπ\n",
            },
        )
        self.assertEqual(
            self.json_result(
                self.tk(
                    "ticket",
                    "list",
                    "--project",
                    "NM",
                    "--status",
                    "todo",
                    "--status",
                    "in_progress",
                    "--priority",
                    "high",
                    "--priority",
                    "urgent",
                    "--label",
                    "keep",
                    "--label",
                    "old",
                    "--search",
                    "cache & queue",
                    "--view",
                    "history",
                    "--cursor",
                    "Y3Vy-_",
                    "--limit",
                    "1",
                )
            ),
            tickets(TICKET),
        )
        self.expect(
            "GET",
            "/tickets?limit=1&q=cache+%26+queue&project=NM&view=history&cursor=Y3Vy-_&status=todo%2Cin_progress&priority=high%2Curgent&label=keep&label=old",
        )

        edits = {
            "title": "New title",
            "body": "\n# Updated\n\n",
            "status": "in_progress",
            "priority": "urgent",
            "labels": ["keep", "release"],
            "links": [TICKET["links"][0], {"url": "https://example.test/new"}],
        }
        changed = {**TICKET, **edits, "version": 4}
        self.replies.extend(
            [
                (200, TICKET),
                (200, changed),
                (200, changed),
                (200, batch("ticket", "NM-12", "Ship tracker")[0]),
            ]
        )
        self.assertEqual(
            self.json_result(
                self.tk(
                    "ticket",
                    "edit",
                    "NM-12",
                    "--title",
                    "New title",
                    "--status",
                    "in_progress",
                    "--priority",
                    "urgent",
                    "--add-label",
                    "keep",
                    "--add-label",
                    "release",
                    "--remove-label",
                    "old",
                    "--add-link",
                    "/artifacts",
                    "--add-link",
                    "https://example.test/new",
                    "--remove-link",
                    "https://example.test/old",
                    "--body-file",
                    "-",
                    stdin=edits["body"],
                )
            ),
            changed,
        )
        self.expect("GET", "/tickets/NM-12")
        self.expect(
            "PATCH", "/tickets/NM-12", author="zeta", body={"version": 3, **edits}
        )
        self.assertEqual(
            self.json_result(self.tk("ticket", "delete", "NM-12")),
            batch("ticket", "NM-12", "Ship tracker")[1],
        )
        self.expect("GET", "/tickets/NM-12")
        self.expect("DELETE", "/tickets/NM-12?version=4", author="zeta")

    def test_doc_commands_and_exact_timestamp_precondition(self):
        self.replies.extend([(201, DOC), (200, page(DOC)), (200, DOC)])
        self.assertEqual(
            self.json_result(
                self.tk("doc", "create", "NM", "Architecture", "--body", DOC["body"])
            ),
            DOC,
        )
        self.expect(
            "POST",
            "/projects/NM/docs",
            author="zeta",
            body={"title": "Architecture", "body": DOC["body"]},
        )
        self.assertEqual(
            self.json_result(self.tk("doc", "list", "NM", "--search", "Architecture")),
            page(DOC),
        )
        self.expect("GET", "/projects/NM/docs?q=Architecture")
        path = f"/docs/{DOC['id']}"
        self.assertEqual(self.json_result(self.tk("doc", "show", DOC["id"])), DOC)
        self.expect("GET", path)
        updated = {
            **DOC,
            "title": "Modern design",
            "body": "",
            "updated_at": "2026-12-01T12:10:00+00:00",
        }
        trashed = batch("doc", None, "Modern design")[0]
        self.replies.extend(
            [(200, DOC), (200, updated), (200, updated), (200, trashed)]
        )
        self.assertEqual(
            self.json_result(
                self.tk(
                    "doc", "edit", DOC["id"], "--title", "Modern design", "--body", ""
                )
            ),
            updated,
        )
        self.expect("GET", path)
        self.expect(
            "PATCH",
            path,
            author="zeta",
            body={"title": "Modern design", "body": "", "updated_at": STAMP},
        )
        output = self.tk(
            "doc", "delete", DOC["id"], flags=["--server", self.url, "--as", "zeta"]
        )
        self.assertEqual(
            (output.returncode, output.stdout, output.stderr),
            (
                0,
                f"moved “Modern design” to trash. undo: tk trash restore {'e' * 32}\n",
                "",
            ),
        )
        self.expect("GET", path)
        self.expect(
            "DELETE",
            f"{path}?updated_at=2026-12-01T12%3A10%3A00%2B00%3A00",
            author="zeta",
        )

    def test_trash_commands_send_batch_ids(self):
        entry = {
            "id": "e" * 32,
            "root_type": "ticket",
            "root_id": "f" * 32,
            "deleted_at": STAMP,
            "deleted_by": {"name": "Ada", "login": None},
            "title": "Ship tracker",
            "key": "NM-12",
            "project": {"id": "1" * 32, "key": "NM", "name": "Machine"},
            "counts": {"arcs": 0, "tickets": 1, "docs": 0},
        }
        self.replies.extend([(200, page(entry)), (200, entry), (204, None)])
        output = self.tk(
            "trash", "list", "--search", "ship", flags=["--server", self.url]
        )
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertEqual(
            output.stdout.splitlines()[1].split(),
            [entry["id"], "NM", "ticket", STAMP, "Ada", "Ship", "tracker"],
        )
        self.expect("GET", "/trash?q=ship")
        self.json_result(self.tk("trash", "restore", entry["id"]))
        self.expect("POST", f"/trash/{entry['id']}/restore", author="zeta")
        self.assertEqual(
            self.json_result(self.tk("trash", "purge", entry["id"], "--yes")),
            {"purged": entry["id"]},
        )
        self.expect("DELETE", f"/trash/{entry['id']}", author="zeta")
        refused = self.tk("trash", "purge", entry["id"])
        self.assertEqual(refused.returncode, 2)

    def test_comment_version_conflict_and_no_automatic_retry(self):
        comment_result = {"comment": COMMENT, "ticket_version": 4}
        changed = {**TICKET, "version": 4, "comment_count": 1}
        detail = "NM-12 changed since you read it; fetch the current resource before retrying."
        stale = {"code": "stale_update", "detail": detail, "current": changed}
        # Simulate a comment landing after the preflight GET snapshot but before PATCH.
        self.replies.extend(
            [
                (200, TICKET),
                (409, stale),
                (201, comment_result),
                (200, page(COMMENT)),
                (200, changed),
                (200, {**changed, "version": 5, "status": "done"}),
            ]
        )
        self.assertEqual(
            self.json_result(self.tk("ticket", "edit", "NM-12", "--status", "done"), 4),
            {"ok": False, "status": 409, **stale},
        )
        self.expect("GET", "/tickets/NM-12")
        self.expect(
            "PATCH",
            "/tickets/NM-12",
            author="zeta",
            body={"status": "done", "version": 3},
        )
        self.assertFalse(self.requests)
        self.assertEqual(
            self.json_result(
                self.tk("ticket", "comment", "NM-12", "--body", COMMENT["body"])
            ),
            comment_result,
        )
        self.expect(
            "POST",
            "/tickets/NM-12/comments",
            author="zeta",
            body={"body": COMMENT["body"]},
        )
        proc = self.tk("ticket", "comments", "NM-12", flags=["--server", self.url])
        self.assertEqual(
            (proc.returncode, proc.stdout, proc.stderr),
            (0, f"{STAMP}  zeta  review passed\n", ""),
        )
        self.expect("GET", "/tickets/NM-12/comments")
        self.assertEqual(
            self.json_result(self.tk("ticket", "edit", "NM-12", "--status", "done"))[
                "version"
            ],
            5,
        )
        self.expect("GET", "/tickets/NM-12")
        self.expect(
            "PATCH",
            "/tickets/NM-12",
            author="zeta",
            body={"status": "done", "version": 4},
        )
        self.replies.extend([(200, DOC), (409, {**stale, "detail": "doc changed."})])
        proc = self.tk(
            "doc", "delete", DOC["id"], flags=["--server", self.url, "--as", "zeta"]
        )
        self.assertEqual(
            (proc.returncode, proc.stdout, proc.stderr),
            (
                4,
                "",
                f"tk: doc changed. fix: run 'tk doc show {DOC['id']}', merge your change, and retry.\n",
            ),
        )
        self.expect("GET", f"/docs/{DOC['id']}")
        self.expect(
            "DELETE",
            f"/docs/{DOC['id']}?updated_at=2026-12-01T12%3A00%3A00.123456Z",
            author="zeta",
        )

    def test_arc_commands_and_ticket_assignment(self):
        body = self.home / "arc.md"
        body.write_text("# Arc\n")
        self.replies.extend(
            [
                (201, ARC),
                (200, page(ARC)),
                (200, ARC),
                (200, ARC),
                (200, {**ARC, "version": 3}),
                (200, {**ARC, "version": 3}),
                (200, batch("arc", None, "Hosted")[0]),
                (200, tickets(TICKET)),
                (201, TICKET),
                (200, TICKET),
                (200, {**TICKET, "version": 4}),
            ]
        )
        self.assertEqual(
            self.json_result(
                self.tk(
                    "arc",
                    "create",
                    "NM",
                    "Host Achilles",
                    "--body-file",
                    str(body),
                    "--status",
                    "active",
                )
            ),
            ARC,
        )
        self.expect(
            "POST",
            "/projects/NM/arcs",
            author="zeta",
            body={
                "title": "Host Achilles",
                "description": "# Arc\n",
                "status": "active",
            },
        )
        self.assertEqual(
            self.json_result(
                self.tk(
                    "arc",
                    "list",
                    "NM",
                    "--status",
                    "planned",
                    "--status",
                    "active",
                    "--search",
                    "host",
                    "--limit",
                    "2",
                    "--offset",
                    "1",
                )
            ),
            page(ARC),
        )
        self.expect(
            "GET",
            "/projects/NM/arcs?limit=2&offset=1&q=host&status=planned%2Cactive",
        )
        self.assertEqual(self.json_result(self.tk("arc", "show", ARC["id"])), ARC)
        self.expect("GET", f"/arcs/{ARC['id']}")
        self.assertEqual(
            self.json_result(
                self.tk("arc", "edit", ARC["id"], "--title", "Hosted", "--body", "New")
            )["version"],
            3,
        )
        self.expect("GET", f"/arcs/{ARC['id']}")
        self.expect(
            "PATCH",
            f"/arcs/{ARC['id']}",
            author="zeta",
            body={"title": "Hosted", "description": "New", "version": 2},
        )
        assert (
            self.json_result(self.tk("arc", "delete", ARC["id"]))
            == batch("arc", None, "Hosted")[1]
        )
        self.expect("GET", f"/arcs/{ARC['id']}")
        self.expect("DELETE", f"/arcs/{ARC['id']}?version=3", author="zeta")

        self.json_result(self.tk("ticket", "list", "--arc", ARC["id"]))
        self.expect("GET", f"/tickets?arc={ARC['id']}")
        self.json_result(self.tk("ticket", "create", "NM", "Ship", "--arc", ARC["id"]))
        self.expect(
            "POST",
            "/projects/NM/tickets",
            author="zeta",
            body={"title": "Ship", "arc_id": ARC["id"]},
        )
        self.json_result(self.tk("ticket", "edit", "NM-12", "--no-arc"))
        self.expect("GET", "/tickets/NM-12")
        self.expect(
            "PATCH",
            "/tickets/NM-12",
            author="zeta",
            body={"arc_id": None, "version": 3},
        )

        before = len(self.requests)
        for command in (
            ("arc", "edit", ARC["id"]),
            ("ticket", "edit", "NM-12", "--arc", ARC["id"], "--no-arc"),
        ):
            assert self.json_result(self.tk(*command), 2)["code"] == "usage"
        assert len(self.requests) == before

    def test_arc_human_list_and_stale_fix(self):
        stale = {
            "code": "stale_update",
            "detail": "arc changed.",
            "current": ARC,
        }
        self.replies.extend([(200, page(ARC)), (200, ARC), (409, stale)])
        proc = self.tk("arc", "list", "NM", flags=["--server", self.url])
        self.assertEqual(proc.returncode, 0)
        self.assertIn("DONE/TOTAL", proc.stdout)
        self.assertIn("1/3", proc.stdout)
        self.expect("GET", "/projects/NM/arcs")
        proc = self.tk(
            "arc",
            "edit",
            ARC["id"],
            "--status",
            "done",
            flags=["--server", self.url, "--as", "zeta"],
        )
        self.assertEqual(proc.returncode, 4)
        self.assertIn(f"run 'tk arc show {ARC['id']}'", proc.stderr)
        self.expect("GET", f"/arcs/{ARC['id']}")
        self.expect(
            "PATCH",
            f"/arcs/{ARC['id']}",
            author="zeta",
            body={"status": "done", "version": 2},
        )

    def test_view_commands_and_ticket_list_by_view_name(self):
        filters = ["--project", "NM", "--status", "todo", "--status", "done"]
        filters += ["--label", "ux", "--search", "a b", "--view", "active"]
        sent = {
            "project": "NM",
            "status": ["todo", "done"],
            "label": ["ux"],
            "view": "active",
            "q": "a b",
        }
        renamed = {**VIEW, "name": "hot", "version": 5}
        self.replies.extend([(201, VIEW), (200, page(VIEW)), (200, VIEW)])
        self.replies.extend([(200, VIEW), (200, renamed), (200, VIEW), (204, None)])
        self.assertEqual(
            self.json_result(self.tk("view", "create", "NM / urgent", *filters)), VIEW
        )
        self.expect(
            "POST",
            "/views",
            author="zeta",
            body={"name": "NM / urgent", "filter": sent},
        )
        self.assertEqual(
            self.json_result(self.tk("view", "list", "--search", "nm")), page(VIEW)
        )
        self.expect("GET", "/views?q=nm")
        self.assertEqual(self.json_result(self.tk("view", "show", "nm / URGENT")), VIEW)
        self.expect("GET", "/views/nm%20%2F%20URGENT")
        proc = self.tk("view", "edit", VIEW["id"], "--name", "hot", "--arc", "none")
        self.assertEqual(self.json_result(proc), renamed)
        self.expect("GET", f"/views/{VIEW['id']}")
        self.expect(
            "PATCH",
            f"/views/{VIEW['id']}",
            author="zeta",
            body={"version": 4, "name": "hot", "filter": {"arc": "none"}},
        )
        proc = self.tk("view", "delete", "NM / urgent")
        self.assertEqual(self.json_result(proc), {"deleted": "NM / urgent"})
        self.expect("GET", "/views/NM%20%2F%20urgent")
        self.expect("DELETE", "/views/NM%20%2F%20urgent?version=4", author="zeta")

        self.replies.extend([(200, VIEW), (200, tickets(TICKET))])
        listed = self.tk(
            "ticket",
            "list",
            "--view-name",
            "NM / urgent",
            "--cursor",
            "Y3Vy",
            "--limit",
            "2",
        )
        self.assertEqual(self.json_result(listed), tickets(TICKET))
        self.expect("GET", "/views/NM%20%2F%20urgent")
        self.expect("GET", "/tickets?project=NM&status=todo&q=a+b&limit=2&cursor=Y3Vy")
        proc = self.tk("ticket", "list", "--view-name", "x", "--status", "todo")
        self.assertEqual(self.json_result(proc, 2)["code"], "usage")

        taken = {"code": "duplicate_view_name", "detail": "a view named x exists."}
        self.replies.append((409, taken))
        proc = self.tk("view", "create", "x", flags=["--server", self.url])
        self.assertEqual(proc.returncode, 4)
        self.assertIn("fix: choose another view name.", proc.stderr)
        self.expect("POST", "/views", body={"name": "x", "filter": {}})

    def test_ticket_bulk_edit_sends_read_versions_and_reports_outcomes(self):
        other = {**TICKET, "key": "NM-13", "version": 8}
        applied = {
            "items": [
                {"key": "NM-12", "outcome": "updated", "ticket": TICKET},
                {"key": "NM-13", "outcome": "updated", "ticket": other},
            ]
        }
        self.replies.extend([(200, TICKET), (200, other), (200, applied)])
        self.assertEqual(
            self.json_result(
                self.tk(
                    "ticket",
                    "bulk-edit",
                    "NM-12",
                    "NM-13",
                    "--status",
                    "done",
                    "--priority",
                    "low",
                    "--no-arc",
                    "--add-label",
                    " release",
                    "--remove-label",
                    "old",
                )
            ),
            applied,
        )
        self.expect("GET", "/tickets/NM-12")
        self.expect("GET", "/tickets/NM-13")
        self.expect(
            "PATCH",
            "/tickets",
            author="zeta",
            body={
                "tickets": [
                    {"key": "NM-12", "version": 3},
                    {"key": "NM-13", "version": 8},
                ],
                "changes": {
                    "status": "done",
                    "priority": "low",
                    "arc_id": None,
                    "add_labels": ["release"],
                    "remove_labels": ["old"],
                },
            },
        )

        refused = {
            "code": "stale_update",
            "detail": "NM-13 conflict; no ticket was changed.",
            "items": [
                {"key": "NM-12", "outcome": "not_applied"},
                {"key": "NM-13", "outcome": "conflict", "current": other},
            ],
        }
        self.replies.extend([(200, TICKET), (200, other), (409, refused)])
        self.assertEqual(
            self.json_result(
                self.tk("ticket", "bulk-edit", "NM-12", "NM-13", "--arc", ARC["id"]),
                4,
            ),
            {"ok": False, "status": 409, **refused},
        )
        self.expect("GET", "/tickets/NM-12")
        self.expect("GET", "/tickets/NM-13")
        self.expect(
            "PATCH",
            "/tickets",
            author="zeta",
            body={
                "tickets": [
                    {"key": "NM-12", "version": 3},
                    {"key": "NM-13", "version": 8},
                ],
                "changes": {"arc_id": ARC["id"]},
            },
        )
        self.replies.extend([(200, TICKET), (409, refused)])
        proc = self.tk(
            "ticket",
            "bulk-edit",
            "NM-12",
            "--status",
            "done",
            flags=["--server", self.url, "--as", "zeta"],
        )
        self.assertEqual((proc.returncode, proc.stdout), (4, ""))
        self.assertEqual(
            proc.stderr,
            "tk: NM-13 conflict; no ticket was changed. fix: rerun to use the "
            "current versions, or drop the tickets the error names.\n",
        )
        self.expect("GET", "/tickets/NM-12")
        self.expect(
            "PATCH",
            "/tickets",
            author="zeta",
            body={
                "tickets": [{"key": "NM-12", "version": 3}],
                "changes": {"status": "done"},
            },
        )
        self.replies.extend([(200, TICKET), (200, applied)])
        proc = self.tk(
            "ticket",
            "bulk-edit",
            "NM-12",
            "--status",
            "done",
            flags=["--server", self.url, "--as", "zeta"],
        )
        self.assertEqual(
            (proc.returncode, proc.stdout, proc.stderr),
            (0, "NM-12  updated\nNM-13  updated\n", ""),
        )
        self.expect("GET", "/tickets/NM-12")
        self.expect(
            "PATCH",
            "/tickets",
            author="zeta",
            body={
                "tickets": [{"key": "NM-12", "version": 3}],
                "changes": {"status": "done"},
            },
        )
        for args in (["NM-12"], ["--status", "done"]):
            proc = self.tk("ticket", "bulk-edit", *args)
            self.assertEqual(json.loads(proc.stdout)["code"], "usage")
            self.assertEqual(proc.returncode, 2)

    def test_config_precedence_and_permissions(self):
        proc = self.tk("project", "list", flags=[])
        self.assertEqual(
            (proc.returncode, proc.stderr),
            (
                2,
                "tk: no server configured. fix: run 'tk configure https://<machine>.<tailnet>.ts.net' or set TK_SERVER.\n",
            ),
        )
        self.assertEqual(
            self.json_result(self.tk("configure", self.url + "/", flags=["--json"])),
            {"configured": self.url},
        )
        self.assertEqual(json.loads(self.config.read_text()), {"server": self.url})
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.replies.extend([(200, page()), (200, page()), (200, page())])
        self.json_result(self.tk("project", "list", flags=["--json"]))
        self.expect("GET", "/projects")
        self.config.write_text("invalid config")
        self.json_result(
            self.tk("project", "list", flags=["--json"], env={"TK_SERVER": self.url})
        )
        self.expect("GET", "/projects")
        self.json_result(self.tk("project", "list", env={"TK_SERVER": "invalid env"}))
        self.expect("GET", "/projects")
        self.config.chmod(0o644)
        self.json_result(
            self.tk("configure", "https://example.test/", flags=["--json"])
        )
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        for url in (
            "http://example.test",
            "https://example.test/tasks",
            "https://example.test?",
            "https://example.test#",
            "https://user:password@example.test",
            "https://example.test:99999",
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    self.json_result(self.tk("configure", url, flags=["--json"]), 2)[
                        "code"
                    ],
                    "invalid_server",
                )
        self.assertEqual(
            json.loads(self.config.read_text()), {"server": "https://example.test"}
        )

    def test_human_output_and_author_precedence(self):
        self.replies.extend(
            [
                (200, tickets(TICKET, next_cursor="Y3Vy")),
                (201, PROJECT),
                (201, PROJECT),
                (201, PROJECT),
                (201, PROJECT),
            ]
        )
        out = self.tk("ticket", "list", flags=["--server", self.url])
        self.assertEqual(
            (out.returncode, out.stdout, out.stderr),
            (
                0,
                (
                    "KEY    STATUS  PRIORITY  TITLE\nNM-12  todo    high      Ship tracker\n"
                    "more: repeat with --cursor Y3Vy\n"
                ),
                "",
            ),
        )
        self.expect("GET", "/tickets")
        for flags, env, author, warning in [
            (["--as", "explicit"], {"TK_AUTHOR": "env"}, "explicit", False),
            ([], {"TK_AUTHOR": "env"}, "env", False),
            ([], {}, None, True),
            (["--json"], {}, None, False),
        ]:
            proc = self.tk(
                "project",
                "create",
                "NM",
                "Machine",
                flags=["--server", self.url, *flags],
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            if "--json" in flags:
                self.assertEqual(self.json_result(proc), PROJECT)
            else:
                self.assertEqual(
                    proc.stdout, "archived: false\nkey: NM\nname: Machine\nversion: 7\n"
                )
                self.assertEqual(
                    proc.stderr,
                    "tk: author not set; the server will record your Serve login. set TK_AUTHOR to name an agent.\n"
                    if warning
                    else "",
                )
            self.expect(
                "POST",
                "/projects",
                author=author,
                body={"key": "NM", "name": "Machine"},
            )

    def test_failures_have_stable_exits_and_no_raw_error_body(self):
        for http, data, exit_code, code in [
            (200, b"<html>private content</html>", 2, "invalid_response"),
            (403, {"detail": "forbidden", "private": "must not leak"}, 5, "http_error"),
            (
                404,
                {"code": "ticket_not_found", "detail": "not found"},
                3,
                "ticket_not_found",
            ),
            (
                409,
                {"code": "duplicate_project_key", "detail": "exists", "current": None},
                4,
                "duplicate_project_key",
            ),
            (
                422,
                {"code": "invalid_request", "detail": "invalid field"},
                1,
                "invalid_request",
            ),
            (503, b"<html>private gateway content</html>", 6, "http_error"),
        ]:
            with self.subTest(http=http):
                self.replies.extend([(http, data), (http, data)])
                proc = self.tk("ticket", "show", "NM-12")
                value = self.json_result(proc, exit_code)
                self.assertEqual(
                    (value["ok"], value["status"], value["code"]), (False, http, code)
                )
                self.assertNotIn("private", proc.stdout)
                self.expect("GET", "/tickets/NM-12")
                proc = self.tk("ticket", "show", "NM-12", flags=["--server", self.url])
                self.assertEqual((proc.returncode, proc.stdout), (exit_code, ""))
                self.assertIn("fix:", proc.stderr)
                self.assertNotIn("private", proc.stderr)
                self.expect("GET", "/tickets/NM-12")
        self.replies.append((None, None))
        proc = self.tk("ticket", "show", "NM-12")
        self.assertEqual(self.json_result(proc, 6)["code"], "unreachable")
        self.expect("GET", "/tickets/NM-12")

    def test_local_validation_never_sends_requests(self):
        for args, code in [
            (("ticket", "edit", "NM-12", "--status", "finished"), "usage"),
            (
                ("ticket", "create", "NM", "Title", "--body", "a", "--body-file", "-"),
                "usage",
            ),
            (("doc", "edit", "abcdef"), "usage"),
            (
                ("doc", "create", "NM", "Title", "--body-file", "missing"),
                "invalid_body_file",
            ),
        ]:
            with self.subTest(args=args):
                proc = self.tk(*args)
                self.assertEqual(self.json_result(proc, 2)["code"], code)
        self.assertFalse(self.requests)

    def test_copied_cli_runs_without_workspace(self):
        copied = self.home / "tk"
        shutil.copy2(CLI, copied)
        self.assertTrue(copied.stat().st_mode & stat.S_IXUSR)
        self.replies.append((200, TICKET))
        self.assertEqual(
            self.json_result(self.tk("ticket", "show", "NM-12", script=copied)), TICKET
        )
        self.expect("GET", "/tickets/NM-12")


@unittest.skipUnless(shutil.which("caddy"), "requires the Caddy binary")
def test_exact_cli_file_path_beats_spa_fallback(tmp_path):
    dist = tmp_path / "web/dist"
    (dist / "tasks").mkdir(parents=True)
    # Stage the public file at the location Vite copies it, with a SPA fallback.
    script = CLI.read_bytes()
    (dist / "tasks/cli").write_bytes(script)
    html = b"<!doctype html><title>SPA fallback</title>"
    (dist / "index.html").write_bytes(html)
    with socket.socket() as gateway_socket, socket.socket() as admin_socket:
        gateway_socket.bind((LOOPBACK, 0))
        admin_socket.bind((LOOPBACK, 0))
        gateway_port = gateway_socket.getsockname()[1]
        admin_port = admin_socket.getsockname()[1]
    config = tmp_path / "Caddyfile"
    env = {
        "NM_CADDY_ADMIN_PORT": str(admin_port),
        "XDG_CONFIG_HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path),
    }
    with patch.dict(os.environ, env):
        config.write_text(caddyfile(discover(ROOT), gateway_port, tmp_path))
    log = tmp_path / "caddy.log"
    base = f"http://{LOOPBACK}:{gateway_port}/tasks"
    opener = build_opener(ProxyHandler({}))
    with (
        log.open("wb") as output,
        subprocess.Popen(
            ["caddy", "run", "--config", str(config)],
            env={**os.environ, **env},
            stdout=output,
            stderr=subprocess.STDOUT,
        ) as caddy,
    ):
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    with opener.open(base + "/cli", timeout=2) as response:
                        assert response.status == 200
                        assert response.headers.get_content_type() != "text/html"
                        body = response.read()
                    break
                except URLError as exc:
                    if (
                        not isinstance(exc.reason, ConnectionRefusedError)
                        or caddy.poll() is not None
                        or time.monotonic() >= deadline
                    ):
                        raise AssertionError(log.read_text()) from exc
                    time.sleep(0.05)
            assert body.startswith(b"#!/usr/bin/env python3\n")
            assert body == script
            with opener.open(base, timeout=2) as response:
                assert response.headers.get_content_type() == "text/html"
                assert response.read() == html
        finally:
            caddy.terminate()
            try:
                caddy.wait(timeout=3)
            except subprocess.TimeoutExpired:
                caddy.kill()
                caddy.wait(timeout=3)
