import fcntl
import hashlib
import json
import os
import plistlib
import re
import runpy
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

import pytest
import uvicorn
from nm_core.manifest import LOOPBACK
from nm_svc_artifacts.app import app
from nm_svc_dashboard.machine_health import _validate

CLI = Path(__file__).resolve().parents[3] / "web/public/sync/cli"
API = "/artifacts/api"
HEALTH = ("POST", "/api/machines/reports")
MAX_BYTES = 4096
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
OLD = time.time_ns() - 30 * 86_400 * 10**9  # older than the CLI's FREE_AFTER_DAYS


class Harness:
    """The real artifacts app on loopback, a temp HOME, and a temp scratch root."""

    def __init__(self, tmp_path, url, log):
        self.home = tmp_path / "home"
        self.scratch = tmp_path / "zeta/scratch"
        self.scratch.mkdir(parents=True)
        self.home.mkdir()
        self.config = self.home / ".config/nm-sync/config.json"
        self.state = self.home / ".local/state/nm-sync/state.sqlite3"
        self.url = url
        self.log = log
        self.data = tmp_path / "data"
        # launchctl is a shim that records its argv; real launchd is never touched.
        shims = tmp_path / "bin"
        shims.mkdir()
        self.launchctl = tmp_path / "launchctl.log"
        shim = shims / "launchctl"
        shim.write_text(f'#!/bin/sh\necho "$*" >> {self.launchctl}\n')
        shim.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.home),
            "ZETA_HOME": str(tmp_path / "zeta"),
            "no_proxy": "*",
        }
        self.opener = build_opener(ProxyHandler({}))

    def cli(self, *args, code=0):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(CLI), "--json", *args],
            check=False,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == code, proc.stdout + proc.stderr
        self.stderr = proc.stderr
        return json.loads(proc.stdout)

    def install(self, *args, machine="mini", code=0):
        return self.cli("install", self.url, "--machine", machine, *args, code=code)

    def run(self, *args, code=0, fresh=True):
        """Run once; fresh=True first ages past runs past the 20-hour guard."""
        if fresh and self.state.exists():
            with closing(sqlite3.connect(self.state)) as db, db:
                db.execute("UPDATE runs SET finished_at = '2000-01-01T00:00:00+00:00'")
        self.log.clear()
        self.health.clear()
        return self.cli("run", *args, code=code)

    def api(self, method, path, query=None, payload=None):
        request = Request(
            self.url + API + path + (f"?{urlencode(query)}" if query else ""),
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with self.opener.open(request, timeout=10) as response:
            return json.loads(response.read())

    def tree(self, folder="", prefix=""):
        """Every active file under a server folder, keyed by relative path."""
        page = self.api("GET", "/files", {"folder": folder, "limit": 200})
        found = {prefix + item["name"]: item for item in page["items"]}
        for sub in page["folders"]:
            found.update(self.tree(sub["id"], f"{prefix}{sub['name']}/"))
        return found

    def synced(self, machine="mini"):
        return {
            path.removeprefix(f"scratch/{machine}/"): item
            for path, item in self.tree().items()
        }

    def rows(self):
        with closing(sqlite3.connect(self.data / "artifacts/artifacts.db")) as db:
            return db.execute("SELECT count(*) FROM files").fetchone()[0]

    def write(self, path, data):
        target = self.scratch / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data if isinstance(data, bytes) else data.encode())
        return target

    def mutations(self):
        return [entry for entry in self.log if entry[0] in MUTATING]

    def age(self, path):
        """Set OLD as the mtime of a scratch path and everything under it."""
        top = self.scratch / path
        for folder, dirs, files in os.walk(top):
            for name in dirs + files:
                os.utime(Path(folder, name), ns=(OLD, OLD), follow_symlinks=False)
        os.utime(top, ns=(OLD, OLD), follow_symlinks=False)

    def files(self):
        """Every regular file and directory left under the scratch root."""
        return {
            path.relative_to(self.scratch).as_posix()
            for path in self.scratch.rglob("*")
        }


@pytest.fixture
def sync(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    monkeypatch.setenv("NM_ARTIFACTS_MAX_BYTES", str(MAX_BYTES))
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    log = []
    tamper = set()  # (method, path) whose response sha256 is corrupted
    health, health_status = [], [201]
    before = {}  # (method, path) -> callable run before the app answers

    async def logged(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        request = (scope["method"], scope["path"])
        log.append(request)
        if request in before:
            before[request]()
        if request == HEALTH:
            body = bytearray()
            while True:
                chunk = await receive()
                body += chunk["body"]
                if not chunk.get("more_body"):
                    break
            health.append(json.loads(body))
            status = health_status[0]
            headers = [] if status is not None else [(b"content-length", b"2")]
            await send(
                {
                    "type": "http.response.start",
                    "status": status or 201,
                    "headers": headers,
                }
            )
            if status is not None:
                await send({"type": "http.response.body", "body": b"{}"})
            # With no final body, uvicorn closes the socket before completing the response.
            return

        async def send_tampered(message):
            if message["type"] == "http.response.body":
                # Same length, so Content-Length stays valid.
                message["body"] = re.sub(
                    rb'"sha256":"[0-9a-f]{64}"',
                    b'"sha256":"' + b"0" * 64 + b'"',
                    message["body"],
                )
            await send(message)

        await app(scope, receive, send_tampered if request in tamper else send)

    sock = socket.socket()
    sock.bind((LOOPBACK, 0))
    server = uvicorn.Server(uvicorn.Config(logged, log_level="warning", lifespan="on"))
    thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "no startup"
            time.sleep(0.02)
        harness = Harness(tmp_path, f"http://{LOOPBACK}:{sock.getsockname()[1]}", log)
        harness.health, harness.health_status = health, health_status
        harness.tamper = tamper
        harness.before = before
        yield harness
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


def sha(data):
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def skipped(report):
    return {entry["path"]: entry["reason"] for entry in report["skipped"]}


TREE = {
    "notes.md": "root note",
    "lanes/nm-ux.md": "lane",
    "lanes/run-1/log.txt": "x" * 3000,
    "project/a/b/c/deep.json": '{"deep": true}',
    "project/a/bin.dat": bytes(range(256)),
    "naïve dir/file.txt": "unicode folder",
}


def test_install_writes_config_and_refuses_a_taken_machine_name(sync):
    sync.write("a.txt", "a")
    config = sync.install()
    assert config.pop("dry_run")["upload"]["."]["files"] == 1
    assert config == {
        "server": sync.url,
        "machine": "mini",
        "scratch": str(sync.scratch),
        "path_detail": "aggregate",
    }
    path = sync.home / ".config/nm-sync/config.json"
    assert json.loads(path.read_text()) == config
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not sync.mutations()
    assert sync.install(machine="a/b", code=2)["code"] == "invalid_machine"
    sync.run()

    scratch = sync.api("GET", "/files", {"folder": "", "limit": 1})["folders"][0]
    taken = sync.api(
        "POST", "/folders", payload={"name": "laptop", "parent_id": scratch["id"]}
    )
    assert sync.install(machine="laptop", code=4)["code"] == "machine_exists"
    # A refused install keeps the state of the current machine.
    assert sync.cli("status")["files"] == 1
    assert sync.install("--reuse", machine="laptop")["machine"] == "laptop"
    sync.write("one.txt", "one")
    sync.run()
    assert ("POST", f"{API}/folders") not in sync.log
    assert sync.tree(taken["id"]).keys() == {"a.txt", "one.txt"}
    # The state now knows the folder, so a plain reinstall is not refused.
    assert sync.install(machine="laptop")["machine"] == "laptop"


def test_nested_tree_uploads_once_and_dry_run_never_writes(sync):
    sync.install()
    for path, data in TREE.items():
        sync.write(path, data)

    # (h) a dry run reports the work but sends no mutating request.
    report = sync.run("--dry-run")
    assert sync.log and not sync.mutations()
    assert report["dry_run"] and report["upload"] == {
        ".": {"files": 1, "bytes": 9},
        "lanes": {"files": 1, "bytes": 4},
        "lanes/run-1": {"files": 1, "bytes": 3000},
        "project": {"files": 2, "bytes": 14 + 256},
        "naïve dir": {"files": 1, "bytes": 14},
    }
    assert sync.tree() == {}

    # (a) every file lands in scratch/<machine>/... with the local sha256.
    report = sync.run()
    assert report["ok"] and not report["skipped"] and not report["failed"]
    remote = sync.tree()
    assert {path: item["sha256"] for path, item in remote.items()} == {
        f"scratch/mini/{path}": sha(data) for path, data in TREE.items()
    }
    assert sync.state.exists() and not sync.state.is_relative_to(sync.scratch)

    # (b) a second run sends no artifact writes.
    report = sync.run()
    assert report["unchanged"] == len(TREE) and not report["upload"]
    assert sync.mutations() == [HEALTH]

    status = sync.cli("status")
    assert status["files"] == len(TREE) and status["last_run"]["unchanged"] == len(TREE)

    # (h) after a change, the dry run still trashes nothing and uploads nothing.
    sync.write("notes.md", "changed root note")
    assert sync.run("--dry-run")["upload"] == {".": {"files": 1, "bytes": 17}}
    assert not sync.mutations()


def test_changed_file_uploads_once_and_trashes_the_old_version(sync):
    sync.install()
    sync.write("project/plan.md", "v1")
    sync.write("project/other.md", "same")
    sync.run()
    old = sync.synced()["project/plan.md"]

    sync.write("project/plan.md", "version two")
    report = sync.run()
    assert report["replaced"] == 1 and report["unchanged"] == 1
    assert sync.mutations() == [
        ("POST", f"{API}/files"),
        ("DELETE", f"{API}/files/{old['id']}"),
        HEALTH,
    ]
    assert sync.synced()["project/plan.md"]["sha256"] == sha("version two")
    trash = sync.api("GET", "/trash")["items"]
    assert [(t["root_type"], t["name"]) for t in trash] == [("file", "plan.md")]


def test_secret_names_and_contents_are_skipped_and_listed(sync):
    sync.install()
    names = [
        ".env",
        ".env.local",
        "server.pem",
        "tls.key",
        "cert.p12",
        "cert.pfx",
        "login.keychain-db",
        "vault.kdbx",
        "id_rsa",
        "id_ecdsa.pub",
        "id_ed25519",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".ghtoken",
        "API_TOKEN.txt",
        "client-secret.json",
        "credentials.json",
        "Passwords.csv",
        "auth.json",
        "cookies.sqlite",
    ]
    # Built at run time so no secret-shaped literal sits in the repo.
    contents = {
        "private-key.txt": "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nabc",
        "gh.txt": "token gh" + "p_" + "A" * 36,
        "pat.txt": "github_" + "pat_" + "B" * 22,
        "anthropic.txt": "sk-" + "ant-" + "C" * 24,
        "openai.txt": "sk-" + "D" * 40,
        "aws.txt": "AKIA" + "E" * 16,
        "slack.txt": "xox" + "b-" + "1" * 12,
        "google.txt": "AIza" + "F" * 35,
    }
    for name in names:
        sync.write(f"keys/{name}", "harmless")
    for name, data in contents.items():
        sync.write(f"notes/{name}", f"prefix\n{data}\nsuffix")
    sync.write("notes/clean.txt", "nothing to see")
    # Inside a folder, Login Data marks the folder a browser profile instead.
    sync.write("Login Data", "harmless")

    report = sync.run()
    assert skipped(report) == {
        "Login Data": "secret_name",
        **{f"keys/{name}": "secret_name" for name in names},
        **{f"notes/{name}": "secret_content" for name in contents},
    }
    assert sync.synced().keys() == {"notes/clean.txt"}
    status = sync.cli("status")
    assert skipped(status["last_run"]) == skipped(report)


def test_excluded_data_and_files_over_max_bytes_are_skipped_and_listed(sync):
    sync.install()
    for path in [
        "web/node_modules/pkg/index.js",
        "tool/.venv/bin/python",
        "tool/__pycache__/m.pyc",
        "repo/.git/HEAD",
        "cu/Chrome.app/Contents/Info.plist",
        "cu/browsers/chromium/chrome",
        "cu/vm/disk.raw",
        "Caches/blob",
        "build/out.o",
        ".worktrees/wt/file.txt",
    ]:
        sync.write(path, "rebuildable")
    for path in ["vm.img", "installer.dmg", "notes/.DS_Store", "app.sock", "uv.lock"]:
        sync.write(path, "heavy")
    sync.write("big/huge.log", "z" * (MAX_BYTES + 1))
    sync.write("big/fits.log", "z" * MAX_BYTES)

    report = sync.run()
    assert skipped(report) == {
        "web/node_modules": "excluded",
        "tool/.venv": "excluded",
        "tool/__pycache__": "excluded",
        "repo/.git": "excluded",
        "cu/Chrome.app": "excluded",
        "cu/browsers": "excluded",
        "cu/vm": "excluded",
        "Caches": "excluded",
        "build": "excluded",
        ".worktrees": "excluded",
        "vm.img": "excluded",
        "installer.dmg": "excluded",
        "notes/.DS_Store": "excluded",
        "app.sock": "excluded",
        "uv.lock": "excluded",
        "big/huge.log": "too_large",
    }
    assert sync.synced().keys() == {"big/fits.log"}


def test_browser_profile_directories_are_skipped_whole(sync):
    sync.install()
    for path in [
        "run/chrome/Preferences",
        "run/chrome/Cookies",
        "run/chrome/Local Storage/leveldb/x.log",
        "run/chrome/History",
        "run/newer/Preferences",
        "run/newer/Network/Cookies",
        "run/newer/Web Data",
        "run/user-data/Local State",
        "run/user-data/Default/History",
        "run/firefox/prefs.js",
        "run/firefox/cookies.sqlite",
        "run/firefox/places.sqlite",
        "run/copied/Login Data",
        "run/copied/History",
        "run/bare/Network/Cookies",
        "run/bare/Web Data",
        "notes/Preferences",
    ]:
        sync.write(path, "profile data")

    report = sync.run()
    profiles = [
        "run/bare",
        "run/chrome",
        "run/copied",
        "run/newer",
        "run/user-data",
        "run/firefox",
    ]
    assert skipped(report) == {path: "browser_profile" for path in profiles}
    assert sync.synced().keys() == {"notes/Preferences"}


def test_names_the_server_would_rewrite_are_skipped(sync):
    sync.install()
    bad_files = ["trailing.txt ", " leading.txt", "back\\slash.txt", "bell\x07.txt"]
    for name in bad_files:
        sync.write(f"names/{name}", "data")
    sync.write("x" * 101 + "/inside.txt", "long folder name")
    sync.write("names/fine name.txt", "data")

    report = sync.run()
    assert skipped(report) == {
        **{f"names/{name}": "name" for name in bad_files},
        "x" * 101: "name",
    }
    assert sync.synced().keys() == {"names/fine name.txt"}


def test_lost_state_reconciles_without_new_rows(sync):
    sync.install()
    for path, data in TREE.items():
        sync.write(path, data)
    sync.run()
    before = sync.rows()

    sync.state.unlink()
    report = sync.run()
    assert report["ok"] and report["reconciled"] == len(TREE)
    assert sync.mutations() == [HEALTH]
    assert sync.rows() == before
    assert sync.run()["unchanged"] == len(TREE)


def test_symlinks_are_not_followed(sync, tmp_path):
    sync.install()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("outside the root")
    (sync.scratch / "linked-dir").symlink_to(outside, target_is_directory=True)
    (sync.scratch / "linked-file.txt").symlink_to(outside / "private.txt")
    sync.write("real.txt", "inside")

    report = sync.run()
    assert skipped(report) == {"linked-dir": "symlink", "linked-file.txt": "symlink"}
    assert sync.synced().keys() == {"real.txt"}
    names = {
        item["name"] for item in sync.api("GET", "/files", {"everywhere": "1"})["items"]
    }
    assert "private.txt" not in names


def test_unreachable_server_fails_the_run_and_frees_nothing(sync):
    sync.install()
    sync.write("a.txt", "a")
    sync.write("cold/b.txt", "b")
    sync.run()
    sync.age("cold")
    config = sync.home / ".config/nm-sync/config.json"
    data = json.loads(config.read_text())
    with socket.socket() as closed:
        closed.bind((LOOPBACK, 0))
        data["server"] = f"http://{LOOPBACK}:{closed.getsockname()[1]}"
    config.write_text(json.dumps(data))
    sync.write("a.txt", "changed")
    report = sync.run(code=1)
    assert not report["ok"] and "cannot reach" in report["error"]
    assert report["free"] == {} and (sync.scratch / "cold/b.txt").exists()
    status = sync.cli("status")
    assert status["freed_files"] == 0
    assert sync.synced()["a.txt"]["sha256"] == sha("a")


def test_a_folder_trashed_on_the_page_is_resolved_again(sync):
    sync.install()
    sync.write("project/a.txt", "a")
    sync.age("project/a.txt")
    sync.run()
    scratch = sync.api("GET", "/files", {"folder": "", "limit": 1})["folders"][0]
    machine = sync.api("GET", "/files", {"folder": scratch["id"], "limit": 1})
    sync.api("DELETE", f"/folders/{machine['folders'][0]['id']}")

    # New files resolve the folders again; the free check finds a.txt trashed.
    sync.write("other/b.txt", "b")
    sync.age("project")
    report = sync.run()
    assert report["ok"] and report["upload"] == {"other": {"files": 1, "bytes": 1}}
    assert (sync.scratch / "project/a.txt").read_text() == "a"

    # Local data wins: the next run uploads the unchanged file again.
    report = sync.run()
    assert report["upload"] == {"project": {"files": 1, "bytes": 1}}
    assert sync.synced().keys() == {"project/a.txt", "other/b.txt"}


def test_reinstall_with_another_machine_uploads_into_the_new_folder(sync):
    sync.install()
    sync.write("project/a.txt", "a")
    sync.run()
    sync.install(machine="laptop")
    report = sync.run()
    assert report["ok"] and report["upload"] == {"project": {"files": 1, "bytes": 1}}
    assert sync.tree().keys() == {
        "scratch/mini/project/a.txt",
        "scratch/laptop/project/a.txt",
    }


def test_a_server_copy_that_differs_is_trashed_and_reported(sync):
    sync.install()
    sync.write("a.txt", "a")
    sync.tamper.add(("POST", f"{API}/files"))
    report = sync.run(code=1)
    assert not report["ok"]
    assert report["failed"] == [{"path": "a.txt", "error": "server copy differs"}]
    files = [entry for entry in sync.mutations() if entry[1].startswith(f"{API}/files")]
    [(_, upload), (method, trashed)] = files
    assert upload == f"{API}/files" and method == "DELETE"
    assert sync.tree() == {}
    assert trashed.startswith(f"{API}/files/")
    trash = sync.api("GET", "/trash")["items"]
    assert [(t["root_type"], t["name"]) for t in trash] == [("file", "a.txt")]
    assert sync.cli("status")["files"] == 0


# Free pass table: path -> the design 4.5 rule that keeps it, or None when freed.
FREE_CASES = {
    "cold/a.txt": None,
    "cold/sub/deep/b.bin": None,
    "lanes/run-1/log.txt": None,  # a lanes/<entry> unit is freed on its own
    "hot/old.txt": "2: hot unit (hot/new.txt is fresh)",
    "busybuild/a.txt": "2: hot unit (busybuild/build/new.o in an excluded dir)",
    "busyprofile/a.txt": "2: hot unit (busyprofile/p/History in a browser profile)",
    "lanes/busy/old.txt": "2: hot lanes/<entry> unit",
    "root.txt": "3: file directly in the scratch root",
    "lanes/state.txt": "3: file directly in lanes/",
    "docs/plan.md": "3: *.md",
    "young/a.txt": "4: young file",
    "changed/a.txt": "5: changed bytes with the same mtime",
    "gone/a.txt": "6: server 404",
    "differs/a.txt": "6: server sha mismatch",
    "secret/.env": "4.1: the name is now a secret name",
    "excl/build/a.txt": "4.1: the file is now in an excluded dir",
}
# Uploaded under the first name, then renamed with its state row: the server
# copy still matches, so only the current classification keeps the file.
RENAMED = {"secret/.env": "secret/a.txt", "excl/build/a.txt": "excl/a.txt"}
FRESH = {"hot/new.txt", "lanes/busy/new.txt", "young/a.txt"}
COLD_UNITS = [
    *["cold", "lanes/run-1", "docs", "changed", "gone", "differs"],
    *["busybuild", "busyprofile", "secret", "excl"],
]


def test_free_pass_frees_only_files_that_pass_every_rule(sync):
    sync.install()
    for path in [*FREE_CASES, *FRESH]:
        first = RENAMED.get(path, path)
        sync.write(first, f"data {path}")
        if path not in FRESH:
            sync.age(first)
    sync.write("busybuild/build/new.o", "excluded, never uploaded")
    sync.write("busyprofile/p/Local State", "browser profile, never uploaded")
    sync.write("busyprofile/p/History", "browser profile, never uploaded")
    # Fresh directories keep every unit hot, so the first run frees nothing.
    assert sync.run()["free"] == {}
    remote = sync.synced()
    remote = {path: remote[RENAMED.get(path, path)] for path in FREE_CASES} | {
        path: remote[path] for path in FRESH
    }
    with closing(sqlite3.connect(sync.state)) as db, db:
        for path, first in RENAMED.items():
            (sync.scratch / path).parent.mkdir(exist_ok=True)
            (sync.scratch / first).rename(sync.scratch / path)
            db.execute("UPDATE files SET path = ? WHERE path = ?", (path, first))

    sync.api("DELETE", f"/files/{remote['gone/a.txt']['id']}")
    sync.tamper.add(("GET", f"{API}/files/{remote['differs/a.txt']['id']}"))
    changed = sync.scratch / "changed/a.txt"
    changed.write_bytes(b"X" * changed.stat().st_size)
    for name in COLD_UNITS:
        sync.age(name)
    os.utime(sync.scratch / "lanes", ns=(OLD, OLD))  # lanes/state.txt: rule 3 only
    os.utime(sync.scratch / "busybuild/build/new.o")  # an agent still builds here
    os.utime(sync.scratch / "busyprofile/p/History")  # a browser still runs here
    freed = {path for path, rule in FREE_CASES.items() if rule is None}
    size = {path: len(f"data {path}") for path in freed}
    expected = {
        "cold": {"files": 2, "bytes": size["cold/a.txt"] + size["cold/sub/deep/b.bin"]},
        "lanes/run-1": {"files": 1, "bytes": size["lanes/run-1/log.txt"]},
    }
    kept = {"gone/a.txt": "not_on_server", "differs/a.txt": "server_differs"}
    before = sync.files()

    # 7: a dry run reports what it would free and deletes nothing.
    report = sync.run("--dry-run")
    assert report["free"] == expected
    assert {k["path"]: k["reason"] for k in report["kept"]} == kept
    assert sync.files() == before and not sync.mutations()

    report = sync.run()
    assert report["ok"] and report["free"] == expected
    assert {k["path"]: k["reason"] for k in report["kept"]} == kept
    # Freed files go, then only the directories that became empty.
    assert sync.files() == before - freed - {
        "cold",
        "cold/sub",
        "cold/sub/deep",
        "lanes/run-1",
    }
    status = sync.cli("status")
    assert (status["freed_files"], status["freed_bytes"]) == (3, sum(size.values()))


def test_free_pass_never_unlinks_outside_the_scratch_root(sync, tmp_path):
    sync.install()
    sync.write("proj/sub/f.txt", "same bytes")
    sync.run()
    outside = tmp_path / "outside"
    (sync.scratch / "proj/sub").rename(outside)
    (sync.scratch / "proj/sub").symlink_to(outside, target_is_directory=True)
    sync.age("proj")
    os.utime(outside / "f.txt", ns=(OLD, OLD))

    report = sync.run()
    assert report["free"] == {}
    assert report["kept"] == [{"path": "proj/sub/f.txt", "reason": "outside"}]
    assert (outside / "f.txt").read_text() == "same bytes"


def test_free_pass_keeps_a_file_edited_during_the_server_check(sync):
    sync.install()
    sync.write("cold/a.txt", "old bytes")
    sync.run()
    sync.age("cold")
    artifact = sync.synced()["cold/a.txt"]["id"]
    sync.before[("GET", f"{API}/files/{artifact}")] = lambda: (
        sync.scratch / "cold/a.txt"
    ).write_text("new bytes")

    assert sync.run()["free"] == {}
    assert (sync.scratch / "cold/a.txt").read_text() == "new bytes"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod 000 directories")
def test_free_pass_keeps_a_unit_with_an_unreadable_subtree(sync):
    # The CLI runs in a subprocess, so no root-safe way to fake the OSError.
    sync.install()
    sync.write("plain/a.txt", "plain")
    sync.write("plain/sub/b.txt", "walked")
    sync.write("built/a.txt", "built")
    sync.write("built/build/deep/c.o", "excluded")
    sync.run()
    sync.age("plain")
    sync.age("built")
    locked = [sync.scratch / "plain/sub", sync.scratch / "built/build/deep"]
    try:
        for folder in locked:
            folder.chmod(0)
        assert sync.run()["free"] == {}
    finally:
        for folder in locked:
            folder.chmod(0o755)
    assert {"plain/a.txt", "built/a.txt"} <= sync.files()


def test_pull_restores_bytes_and_mtime_and_never_overwrites(sync):
    sync.install()
    sync.write("cold/a.txt", "alpha")
    sync.write("cold/sub/b.bin", bytes(range(256)))
    sync.run()
    sync.age("cold")
    assert sync.run()["free"] == {"cold": {"files": 2, "bytes": 5 + 256}}
    assert not (sync.scratch / "cold").exists()

    result = sync.cli("pull", str(sync.scratch / "cold/a.txt"))
    assert result == {"ok": True, "pulled": ["cold/a.txt"], "failed": []}
    restored = sync.scratch / "cold/a.txt"
    assert restored.read_text() == "alpha" and restored.stat().st_mtime_ns == OLD
    assert sync.cli("status")["freed_files"] == 1

    sync.write("cold/sub/b.bin", "local edit")
    result = sync.cli("pull", str(sync.scratch / "cold"), code=1)
    assert result["failed"] == [
        {"path": "cold/sub/b.bin", "error": "a different local file exists"}
    ]
    assert (sync.scratch / "cold/sub/b.bin").read_text() == "local edit"
    assert sync.cli("status")["freed_files"] == 1

    # Without state, --from walks the server folder instead.
    sync.state.unlink()
    (sync.scratch / "cold/sub/b.bin").unlink()
    result = sync.cli("pull", "--from", "mini", str(sync.scratch / "cold"))
    assert result["pulled"] == ["cold/a.txt", "cold/sub/b.bin"]
    assert (sync.scratch / "cold/sub/b.bin").read_bytes() == bytes(range(256))


def test_pull_refuses_bytes_that_differ_from_the_state_sha(sync):
    sync.install()
    sync.write("cold/a.txt", "alpha")
    sync.run()
    sync.age("cold")
    assert sync.run()["free"] == {"cold": {"files": 1, "bytes": 5}}
    (sync.data / "artifacts/blobs" / sha("alpha")[:2] / sha("alpha")).write_text(
        "bravo"
    )

    result = sync.cli("pull", str(sync.scratch / "cold"), code=1)
    assert result["failed"] == [
        {"path": "cold/a.txt", "error": "downloaded sha256 differs"}
    ]
    assert sync.files() == {"cold"}  # no restored file and no temp file
    assert sync.cli("status")["freed_files"] == 1


def test_install_bootstraps_the_agent_and_uninstall_removes_only_its_plist(sync):
    agents = sync.home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    other = agents / "dev.neenmachine.dashboard.plist"
    other.write_text("keep")
    sync.install()
    sync.install()  # a reinstall boots the loaded agent out first
    plist = agents / "dev.nmsync.agent.plist"
    agent = plistlib.loads(plist.read_bytes())
    assert agent["Label"] == "dev.nmsync.agent"
    assert agent["ProgramArguments"] == [sys.executable, str(CLI), "run"]
    assert Path(sys.executable).is_absolute()
    assert agent["StartCalendarInterval"] == {"Hour": 3, "Minute": 0}
    assert agent["RunAtLoad"] is True
    assert agent["StandardOutPath"] == str(sync.home / "Library/Logs/nm-sync.log")
    domain = f"gui/{os.getuid()}"
    assert sync.launchctl.read_text().splitlines() == 2 * [
        f"bootout {domain}/dev.nmsync.agent",
        f"bootstrap {domain} {plist}",
    ]

    assert sync.cli("uninstall") == {"plist": str(plist), "removed": True}
    assert sorted(agents.iterdir()) == [other]
    assert sync.launchctl.read_text().splitlines()[-1] == (
        f"bootout {domain}/dev.nmsync.agent"
    )
    assert sync.cli("status")["machine"] == "mini"  # config and state stay


def test_a_run_within_20_hours_of_a_full_success_sends_no_requests(sync):
    sync.install()
    sync.write("a.txt", "a")
    assert sync.run()["ok"]
    assert sync.run(fresh=False).keys() == {"ok", "recent_success"}
    assert sync.log == []
    sync.write("b.txt", "b")
    assert sync.run()["upload"]  # once the success is old, the run works again


def test_an_only_run_runs_one_pass_and_is_never_a_full_success(sync):
    sync.write("cold/a.txt", "a")
    sync.age("cold")
    sync.install("--no-agent")
    assert not sync.launchctl.exists()
    assert not (sync.home / "Library/LaunchAgents").exists()

    report = sync.run("--only", "upload")
    assert report["ok"] and report["upload"] and report["free"] == {}
    assert (sync.scratch / "cold/a.txt").exists() and not sync.health
    # Not a full success: the next plain run is not stopped by the 20-hour guard.
    assert sync.run(fresh=False)["free"] == {"cold": {"files": 1, "bytes": 1}}
    # The guard stops only plain runs; a manual --only run still works.
    sync.write("b.txt", "b")
    assert sync.run("--only", "upload", fresh=False)["upload"]

    sync.install()  # adds the agent and keeps the state
    assert "bootstrap" in sync.launchctl.read_text()
    assert sync.cli("status")["files"] == 2


def test_a_concurrent_run_exits_on_the_lock(sync):
    sync.install()
    sync.write("a.txt", "a")
    with (sync.state.with_suffix(".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert sync.run(code=1)["code"] == "busy"
        assert sync.log == []
    assert sync.run()["ok"]


def test_health_migrates_old_config_and_posts_after_commit(sync):
    sync.install("--no-agent")
    original = json.loads(sync.config.read_text())
    original.pop("path_detail")
    sync.config.write_text(json.dumps(original))
    sync.config.chmod(0o644)
    cold = sync.write("cold-private/note.txt", "cold")
    sync.age("cold-private")
    sync.write("lanes/local-private/name.txt", "keep")
    assert not sync.run("--dry-run")["failed"] and not sync.health
    assert json.loads(sync.config.read_text()) == original

    committed = []

    def read_last_run():
        with closing(sqlite3.connect(sync.state)) as db:
            committed.append(
                db.execute(
                    "SELECT started_at, finished_at, ok, report_json "
                    "FROM runs ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
            )

    sync.before[HEALTH] = read_last_run
    result = sync.run()
    assert len(sync.health) == len(committed) == 1
    payload = sync.health[0]
    _validate(payload, datetime.now(UTC))
    stored = json.loads(sync.config.read_text())
    machine_id = stored["machine_id"]
    assert re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{19}", machine_id)
    assert payload["machine_id"] == machine_id
    assert stored == {**original, "machine_id": machine_id, "path_detail": "aggregate"}
    assert stat.S_IMODE(sync.config.stat().st_mode) == 0o600
    started, finished, ok, report_json = committed[0]
    assert json.loads(report_json) == result and ok and not cold.exists()
    assert payload["sync"] == {
        "started_at": started,
        "finished_at": finished,
        "ok": True,
        "error_code": None,
        "failed_count": 0,
        "uploaded_bytes": 8,
        "freed_bytes": 4,
        "worktrees_removed": 0,
        "worktrees_freed_bytes": 0,
    }
    assert payload["scratch"]["largest"] == payload["worktrees"]["largest"] == []
    assert "private" not in json.dumps(payload)

    assert (
        sync.install("--no-agent", "--path-detail", "named")["machine_id"] == machine_id
    )
    assert sync.install("--no-agent")["path_detail"] == "named"
    assert sync.run()["ok"] and len(sync.health) == 1
    assert sync.health[0]["machine_id"] == machine_id
    assert {row["path"] for row in sync.health[0]["scratch"]["largest"]} == {
        "~/.zeta/scratch/lanes/local-private"
    }
    assert "machine_id" not in sync.install("--no-agent", machine="other")
    assert json.loads(sync.config.read_text())["path_detail"] == "aggregate"


@pytest.mark.parametrize("status", [404, 409, 422, 500, None])
def test_health_report_failure_does_not_change_sync_or_frees(sync, status):
    sync.install("--no-agent")
    file = sync.write("cold/note.txt", "free after verification")
    excluded = sync.write("cold/.env", "do not send")
    sync.age("cold")
    sync.health_status[0] = status
    result = sync.run()
    assert result["ok"] and result["error"] is None and len(sync.health) == 1
    assert not file.exists() and excluded.exists()
    assert set(sync.synced()) == {"cold/note.txt"}
    reason = (
        "report unreachable" if status is None else f"report rejected (HTTP {status})"
    )
    assert f"nm-sync: machine health: {reason}" in sync.stderr


@pytest.mark.parametrize(
    "power,expected_error",
    [
        ("laptop", False),
        ("laptop-good", False),
        ("desktop", True),
        ("missing", True),
        ("malformed", True),
        ("range", True),
        ("bad-condition", True),
    ],
)
def test_health_only_reports_allowlisted_measurements(
    tmp_path, monkeypatch, power, expected_error
):
    cli = runpy.run_path(str(CLI))
    collect = cli["collect_health"]
    laptop = power in {"laptop", "laptop-good"}
    power_health = {
        "sppower_battery_health_maximum_capacity": "91%"
        if power != "range"
        else "101%",
        "sppower_battery_cycle_count": 248,
        "sppower_battery_health": {
            "laptop-good": "Good",
            "bad-condition": "private-condition",
        }.get(power, "Normal"),
        "sppower_battery_serial_number": "private-serial",
    }

    def command(name, *_args, timeout=5):
        assert 0 < timeout <= (30 if name == "du" else 5)
        if name == "system_profiler":
            if power == "missing":
                raise FileNotFoundError
            if power == "malformed":
                return b"private-malformed"
            battery = (
                {}
                if power == "desktop"
                else {"sppower_battery_health_info": power_health}
            )
            return json.dumps({"SPPowerDataType": [battery]}).encode()
        if name == "sw_vers":
            return b"26.1\n" if laptop else b"private-version"
        if name == "sysctl":
            return f"{{ sec = {int(time.time()) - 600}, usec = 1 }}".encode()
        if name == "du":
            raise subprocess.TimeoutExpired(name, timeout)
        pytest.fail(f"unexpected command {name}")

    monkeypatch.setitem(collect.__globals__, "health_command", command)
    (tmp_path / "group").mkdir()
    report = {
        "ok": False,
        "error": "private error",
        "upload": {"private": {"bytes": 2**63 - 1}},
        "free": {"another-private": {"bytes": 4}},
        "failed": [{"path": "private path"}],
        "worktrees": {"removed": [{"bytes": 7}, {"bytes": 9}]},
    }
    config = {
        "machine": "mini",
        "machine_id": "a" * 32,
        "scratch": str(tmp_path),
        "path_detail": "aggregate",
    }
    stamp = cli["now"]()
    payload = collect(config, set(), report, stamp, stamp)
    _validate(payload, datetime.now(UTC))
    if laptop:
        assert payload["system"]["os_version"] == "26.1"
        assert payload["system"]["uptime_seconds"] in (600, 601)
        assert payload["battery"] == {
            "maximum_capacity_percent": 91,
            "cycle_count": 248,
            "condition": "normal",
        }
    else:
        assert (
            payload["system"] is None
            and "system_unavailable" in payload["collection_errors"]
        )
    assert (payload["battery"] is None) == expected_error
    assert ("battery_unavailable" in payload["collection_errors"]) == expected_error
    assert (
        payload["scratch"] is None
        and "scratch_size_unavailable" in payload["collection_errors"]
    )
    assert payload["sync"] == {
        "started_at": stamp,
        "finished_at": stamp,
        "ok": False,
        "error_code": "sync_failed",
        "failed_count": 1,
        "uploaded_bytes": 2**63 - 1,
        "freed_bytes": 4,
        "worktrees_removed": 2,
        "worktrees_freed_bytes": 16,
    }
    assert "private" not in json.dumps(payload)
    report["upload"]["overflow"] = {"bytes": 1}
    overflow = collect(config, set(), report, stamp, stamp)
    assert (
        overflow["sync"] is None and "sync_unavailable" in overflow["collection_errors"]
    )


def test_health_reports_a_failed_full_run_to_a_reachable_server(sync):
    sync.install("--no-agent")
    sync.scratch.rmdir()
    result = sync.run(code=1)
    assert not result["ok"] and "not a directory" in result["error"]
    assert len(sync.health) == 1
    payload = sync.health[0]
    assert not payload["sync"]["ok"] and payload["sync"]["error_code"] == "sync_failed"
    assert payload["scratch"] is None and "scratch_size_unavailable" in sync.stderr
    assert str(sync.scratch) not in json.dumps(payload)
