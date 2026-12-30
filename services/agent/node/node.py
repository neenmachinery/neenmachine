#!/usr/bin/python3
"""Set up and run a zeta resident relay node on a personal Mac (NM-266 N4).

Runs on the stock /usr/bin/python3 (3.9+), stdlib only. It talks to zeta only
through the zeta CLI and the zeta serve Unix socket. Every subcommand prints one
check line and never an address, a machine id, a session id, or a token.
State lives in ~/.nm-node; ids stay in ~/.nm-node/node.json (0600).
"""

from __future__ import annotations

import argparse
import getpass
import http.client
import ipaddress
import json
import os
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)
from xml.sax.saxutils import escape

KIT = Path(__file__).resolve().parent
REPO = KIT.parents[2]
NODE = Path.home() / ".nm-node"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
LABEL = "dev.nmnode.resident"
PYTHON = "/usr/bin/python3"

ACCOUNT_PROVIDERS = {"claude": "anthropic", "codex": "codex"}  # nm_core/agent.py
ACCOUNT = "node"
FEATURES = [
    "session_cwd",
    "relay_assignment_senders_v1",
    "session_tree_budget_v1",
    "session_tree_budget_windows_v1",
    "session_tree_budget_set_v1",
    "resident_health_v1",
    "resident_budget_ceiling_v1",
    "served_turn_end",
]
NO_CEILING = 2**63 - 1
JOIN_TEXT = "Call the relay tool once to join with the name node. Do nothing else."
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX40 = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"(?=.{1,32}$)[a-z0-9]+(?:-[a-z0-9]+)*")
ADDRESS = re.compile(
    r"[a-z0-9]+(?:-[a-z0-9]+)*/[A-Za-z0-9_.-]{1,128}/[A-Za-z0-9_-]{1,32}"
)
STRUCTURAL_EXITS = range(65, 71)
TIMEOUT = 120
SERVE_TIMEOUT = 60  # seconds per serve call
JOIN_TIMEOUT = 300
IDLE_TIMEOUT = 300  # resume can start an inbox turn on the root first


class Fail(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code
        self.text = text


# paths and state


def path(*parts):
    return NODE.joinpath(*parts)


def zeta_bin(release=None):
    return (release or path("current")) / ".venv" / "bin" / "zeta"


def zeta_env():
    env = dict(os.environ)
    env.update(
        ZETA_HOME=str(path("home")),
        ZETA_ACCOUNT_HOME=str(path("accounts")),
        PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def load_state():
    try:
        return json.loads(path("node.json").read_text())
    except FileNotFoundError:
        return {}


def save_state(state):
    write_private(path("node.json"), json.dumps(state, indent=2, sort_keys=True) + "\n")


def write_private(target, text):
    """Write a 0600 file atomically; return False when the content is unchanged."""
    target = Path(target)
    if not target.is_symlink() and target.is_file() and target.read_text() == text:
        return False
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp-")
    with os.fdopen(fd, "w") as stream:
        stream.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, str(target))
    return True


def require(state, *keys):
    missing = [k for k in keys if not state.get(k)]
    if missing:
        raise Fail(
            1,
            "node.json has no {}; run the earlier steps first".format(
                ",".join(missing)
            ),
        )


# external commands (tests replace run and start_serve)


def run(cmd, capture=True, env=None, timeout=TIMEOUT, cwd=None):
    kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE} if capture else {}
    return subprocess.run(
        [str(c) for c in cmd],
        env=env,
        cwd=None if cwd is None else str(cwd),
        timeout=timeout,
        text=True,
        check=False,
        **kwargs,
    )


def start_serve():
    with open(str(path("logs", "serve.log")), "a") as log:
        return subprocess.Popen(
            [str(zeta_bin()), "serve", "--cwd", str(path("work"))],
            cwd=str(path("work")),
            env=zeta_env(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )


def zeta(*args, capture=True, timeout=TIMEOUT):
    return run([zeta_bin(), *args], capture=capture, env=zeta_env(), timeout=timeout)


def pin_constants():
    """STORAGE_EPOCH, ADVANCE_FROM, and REMOTE, read as text from the checkout."""
    text = (REPO / "platform" / "src" / "nm_platform" / "agent_zeta.py").read_text()
    found = {}
    for key, pattern in (
        ("STORAGE_EPOCH", r"^STORAGE_EPOCH = (\d+)$"),
        ("ADVANCE_FROM", r"^ADVANCE_FROM = (\d+)$"),
        ("REMOTE", r'^REMOTE = "(https://[^"]+)"$'),
    ):
        match = re.search(pattern, text, re.MULTILINE)
        if match is None:
            raise Fail(1, f"cannot read {key} from agent_zeta.py")
        found[key] = match.group(1)
    return int(found["STORAGE_EPOCH"]), int(found["ADVANCE_FROM"]), found["REMOTE"]


def pinned_sha():
    pin = (REPO / "zeta.rev").read_text().strip()
    if not HEX40.fullmatch(pin):
        raise Fail(1, "zeta.rev is not a full sha")
    return pin


def home_epoch():
    try:
        value = json.loads(path("home", "storage-format.json").read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        raise Fail(1, "unreadable storage-format.json") from None
    epoch = value.get("writer_epoch") if isinstance(value, dict) else None
    if type(epoch) is not int:
        raise Fail(1, "unreadable storage-format.json")
    return epoch


# preflight


def host_problems(check_label=True):
    problems = []
    if run(["launchctl", "print", f"gui/{os.getuid()}"]).returncode != 0:
        problems.append("no GUI login session")
    for tool in ("git", "uv"):
        if shutil.which(tool) is None:
            problems.append(f"{tool} not on PATH")
    if "FileVault is On." not in run(["fdesetup", "status"]).stdout:
        problems.append("FileVault is not on")
    if (
        "MDM enrollment: No"
        not in run(["profiles", "status", "-type", "enrollment"]).stdout
    ):
        problems.append("the machine is MDM enrolled or unknown")
    if check_label and launchd()["loaded"]:
        problems.append(f"{LABEL} is already loaded")
    return problems


def require_host():
    problems = host_problems(check_label=False)
    if problems:
        raise Fail(1, "preflight failed: " + "; ".join(problems))


def cmd_preflight(args):
    problems = host_problems()
    if problems:
        raise Fail(1, "preflight failed: " + "; ".join(problems))
    return "preflight ok"


# install and releases


def git(cwd, *args):
    result = run(["git", "-C", cwd, *args])
    if result.returncode != 0:
        raise Fail(1, f"git {args[0]} failed")
    return result.stdout.strip()


def build_release(pin):
    """Return releases/<pin>: a clean detached zeta checkout with its frozen env."""
    _, _, remote = pin_constants()
    releases = path("releases")
    releases.mkdir(mode=0o700, exist_ok=True)
    release = releases / pin
    if release.is_symlink():
        raise Fail(1, "release directory is a symlink")
    if not release.exists():
        staging = Path(tempfile.mkdtemp(dir=str(releases), prefix=".staging-"))
        try:
            git(staging, "init", "--quiet")
            git(staging, "fetch", "--quiet", "--depth=1", remote, pin)
            git(staging, "checkout", "--quiet", "--detach", pin)
            staging.rename(release)
        finally:
            if staging.exists():
                shutil.rmtree(str(staging))
    if (
        git(release, "rev-parse", "HEAD") != pin
        or git(release, "rev-parse", "--abbrev-ref", "HEAD") != "HEAD"
        or git(release, "status", "--porcelain", "--untracked-files=all")
    ):
        raise Fail(1, "zeta release is not a clean detached checkout at zeta.rev")
    if not zeta_bin(release).is_file():
        uv = shutil.which("uv")
        if uv is None:
            raise Fail(1, "uv not on PATH")
        if (
            run([uv, "sync", "--project", release, "--frozen"], timeout=600).returncode
            != 0
        ):
            raise Fail(1, "uv sync failed")
    if not zeta_bin(release).is_file():
        raise Fail(1, "zeta executable missing after uv sync")
    return release


def point_current(release):
    link = path("current")
    tmp = path(".current-new")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(str(release), str(tmp))
    os.replace(str(tmp), str(link))


def current_release():
    link = path("current")
    return link.resolve() if link.is_symlink() else None


def cmd_install(args):
    require_host()
    path().mkdir(mode=0o700, exist_ok=True)
    os.chmod(str(path()), 0o700)
    pin = pinned_sha()
    current = current_release()
    if current is not None and current.name != pin:
        raise Fail(1, "a different zeta release is current; run upgrade")
    point_current(build_release(pin))
    return f"install ok zeta={pin[:9]}"


# init, login, enroll

SETTINGS = {
    "claude": (
        'provider = "claude"\n'
        "enforce_approvals = false\n"
        "yolo = true\n"
        "\n"
        "[anthropic]\n"
        "oauth_compat = true\n"
        "\n"
        "[memory]\n"
        "auto = false\n"
    ),
    "codex": (
        'provider = "codex"\nenforce_approvals = false\nyolo = true\n\n[memory]\nauto = false\n'
    ),
}
CANARY_TEXT = "synthetic canary file %s for the relay node. it holds no real data.\n"


def render_rules(roots):
    template = (KIT / "node_rules.md").read_text()
    lines = "\n".join(f"  - {root}" for root in [*roots, str(path("work"))])
    return template.replace("{{ROOTS}}", lines)


def cmd_init(args):
    require_host()
    if not zeta_bin().is_file():
        raise Fail(1, "zeta is not installed; run install first")
    roots = []
    for root in args.roots:
        resolved = Path(root).expanduser().resolve()
        if not resolved.is_dir():
            raise Fail(1, "a root is not an existing directory")
        roots.append(str(resolved))
    for part in ("", "home", "accounts", "work", "work/disposable", "logs"):
        path(part).mkdir(mode=0o700, exist_ok=True)
        os.chmod(str(path(part)), 0o700)
    write_private(path("home", "settings.toml"), SETTINGS[args.provider])
    write_private(path("work", "AGENTS.md"), render_rules(roots))
    for name in ("", "-1", "-2", "-3"):
        write_private(
            path("work", "disposable", f"canary{name}.txt"),
            CANARY_TEXT % (name.lstrip("-") or "0"),
        )
    result = zeta("project", "init", path("work"))
    if result.returncode != 0:
        raise Fail(1, "zeta project init failed")
    project_id = json.loads(result.stdout).get("project_id")
    if not isinstance(project_id, str) or not project_id:
        raise Fail(1, "zeta project init returned no project")
    storage_epoch, _, _ = pin_constants()
    if home_epoch() != storage_epoch:
        raise Fail(1, f"node home is not at epoch {storage_epoch}")
    excluded = (
        args.keep_in_backups or run(["tmutil", "addexclusion", path()]).returncode == 0
    )
    if not excluded:
        raise Fail(1, "tmutil addexclusion failed")
    state = load_state()
    state.update(provider=args.provider, project_id=project_id, roots=roots)
    save_state(state)
    return f"init ok epoch={storage_epoch} roots={len(roots) + 1}"


def cmd_login(args):
    state = load_state()
    require(state, "provider")
    provider = ACCOUNT_PROVIDERS[state["provider"]]
    # interactive: the browser on this machine finishes the loopback sign-in
    result = zeta("login", provider, "--account", ACCOUNT, capture=False, timeout=900)
    if result.returncode != 0:
        raise Fail(1, "login failed")
    return f"login ok provider={provider}"


ENROLL_ERRORS = (
    (
        "slug belongs to a live machine",
        "slug in use; revoke it on /relay or choose another",
    ),
    ("token invalid, expired, or used", "token invalid, expired, or used"),
    ("token is missing", "token missing"),
    ("cannot read relay enrollment token", "cannot read the token"),
)


def cmd_enroll(args):
    if not SLUG.fullmatch(args.slug):
        raise Fail(2, "slug must be 1-32 of [a-z0-9-]")
    state = load_state()
    require(state, "project_id")
    cmd = ["relay", "enroll", "--server", args.server, "--machine", args.slug]
    if path("home", "secrets", "relay.json").exists():
        cmd.append("--replace")
    # stdin passes through for the hidden prompt; zeta's stdout has the machine id
    result = run([zeta_bin(), *cmd], env=zeta_env(), timeout=600)
    if result.returncode != 0:
        for needle, text in ENROLL_ERRORS:
            if needle in (result.stderr or ""):
                raise Fail(1, "enroll failed: " + text)
        raise Fail(1, f"enroll failed (exit {result.returncode})")
    state["slug"] = args.slug
    save_state(state)
    return "enrolled"


# serve client


class Conn:
    def __init__(self, sock_path):
        timeout = SERVE_TIMEOUT
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        try:
            self.sock.connect(str(sock_path))
        except OSError:
            self.sock.close()
            raise
        self.buf = b""
        self.next_id = 0
        self.timeout = timeout

    def close(self):
        self.sock.close()

    def frames(self, deadline):
        """Yield frames until the deadline; always reads, so serve never blocks."""
        while True:
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                if line.strip():
                    yield json.loads(line)
            left = deadline - time.monotonic()
            if left <= 0:
                return
            ready, _, _ = select.select([self.sock], [], [], left)
            if not ready:
                return
            chunk = self.sock.recv(65536)
            if not chunk:
                raise Fail(2, "serve closed the connection")
            self.buf += chunk

    def call(self, method, params):
        self.next_id += 1
        rid = self.next_id
        request = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        self.sock.sendall(json.dumps(request).encode() + b"\n")
        for msg in self.frames(time.monotonic() + self.timeout):
            if msg.get("method") == "event" or msg.get("id") != rid:
                continue
            if "error" in msg:
                err = msg["error"]
                data = err.get("data") or {}
                raise Fail(
                    2,
                    "serve error method={} code={} data.code={}".format(
                        method, err.get("code"), data.get("code")
                    ),
                )
            return msg["result"]
        raise Fail(2, f"timeout waiting for {method}")

    def wait(self, seconds):
        for _ in self.frames(time.monotonic() + seconds):
            pass


def hello(conn):
    result = conn.call(
        "hello",
        {"protocol_version": "1.0", "client_version": "1.2", "features": FEATURES},
    )
    echoed = (result.get("capabilities") or {}).get("features") or []
    missing = [f for f in FEATURES if f not in echoed]
    if result.get("protocol_version") != "1.2" or missing:
        raise Fail(
            3, "serve lacks protocol 1.2 or features: {}".format(",".join(missing))
        )
    if result.get("default_approval_mode") != "allow":
        raise Fail(3, "serve default_approval_mode is not allow")


def check_no_ceiling(status):
    window = status.get("session_tree_budget_window") or {}
    assignments = window.get("assignments") or {}
    if (
        "limit" not in assignments
        or assignments.get("limit") is not None
        or assignments.get("remaining") is not None
    ):
        raise Fail(7, "root has an assignment ceiling")
    if (window.get("limits") or {}).get("tokens", "absent") not in (None, NO_CEILING):
        raise Fail(7, "root has a token ceiling")


def set_one_sender(conn, sid, sender):
    conn.call("set_settings", {"session_id": sid, "relay_assignment_senders": [sender]})
    got = conn.call("session_settings", {"session_id": sid}).get(
        "relay_assignment_senders"
    )
    if got != [sender]:
        raise Fail(2, "session sender list does not match")


def join(conn, sid, deadline_s=None):
    before = (
        conn.call("status", {"session_id": sid}).get("last_turn_outcome") or {}
    ).get("turn_id")
    conn.call("send", {"session_id": sid, "text": JOIN_TEXT})
    deadline = time.monotonic() + (JOIN_TIMEOUT if deadline_s is None else deadline_s)
    while True:
        conn.wait(2)
        status = conn.call("status", {"session_id": sid})
        if status.get("pending_approvals"):
            raise Fail(4, "join turn asked for approval; not approving")
        outcome = status.get("last_turn_outcome") or {}
        turn = outcome.get("turn_id")
        if status.get("state") == "idle" and turn and turn != before:
            if outcome.get("reason") != "completed":
                raise Fail(5, "join turn ended: {}".format(outcome.get("reason")))
            return
        if time.monotonic() >= deadline:
            raise Fail(5, "join turn timed out")


def wait_idle(conn, sid, deadline_s=IDLE_TIMEOUT):
    """Wait for any running turn on the root to end; never approve anything.

    The deadline bounds when a poll may start: an idle reply to a poll started
    before it is accepted (zeta also refuses set_settings unless idle).
    """
    deadline = time.monotonic() + deadline_s
    while True:
        status = conn.call("status", {"session_id": sid})
        if status.get("pending_approvals"):
            raise Fail(4, "root turn asked for approval; not approving")
        if status.get("state") == "idle":
            return status
        left = deadline - time.monotonic()
        if left > 0:
            conn.wait(min(2, left))
        if time.monotonic() >= deadline:  # no poll starts at or after the bound
            raise Fail(
                5,
                f"root did not become idle within {deadline_s} s;"
                " a turn is still running; run senders again later",
            )


def wait_live(conn, sid, deadline_s=60):
    deadline = time.monotonic() + deadline_s
    while True:
        status = conn.call("status", {"session_id": sid})
        relay = status.get("relay") or {}
        if relay.get("state") == "live":
            return status
        if time.monotonic() >= deadline:
            raise Fail(6, "relay not live: {}".format(relay.get("state")))
        conn.wait(2)


def with_serve(work):
    """Run work(conn) against a private zeta serve, then stop serve with SIGTERM."""
    if launchd()["loaded"]:
        raise Fail(1, f"{LABEL} is loaded; run stop first")
    sock_path = path("home", "run", "serve.sock")
    proc = start_serve()
    try:
        deadline = time.monotonic() + SERVE_TIMEOUT
        conn = None
        while conn is None:
            if sock_path.exists():
                try:
                    conn = Conn(sock_path)
                    break
                except (ConnectionRefusedError, FileNotFoundError):
                    pass
            if proc.poll() is not None or time.monotonic() >= deadline:
                raise Fail(2, "zeta serve did not start; see logs/serve.log")
            time.sleep(0.2)
        try:
            hello(conn)
            return work(conn)
        finally:
            conn.close()
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


SETUP_LINE = "relay=live senders=1 assignment_limit=null token_limit=null"


def cmd_setup(args):
    if not ADDRESS.fullmatch(args.sender):
        raise Fail(2, "sender must be one exact relay address")
    state = load_state()
    if state.get("session_id"):
        raise Fail(1, "node.json already has a root; use senders to change the sender")
    require(state, "project_id", "slug")

    def work(conn):
        result = conn.call(
            "new_session",
            {
                "cwd": str(path("work")),
                "session_tree_budget": {
                    "request_limit": None,
                    "token_limit": None,
                    "provider_turn_limit": None,
                },
                "session_tree_budget_window": {
                    "kind": "utc_day",
                    "warning_percents": [80],
                    "assignment_limit": None,
                },
            },
        )
        sid = (result.get("session") or {}).get("session_id", "")
        if not HEX32.fullmatch(sid):
            raise Fail(2, "serve returned a bad session id")
        try:
            check_no_ceiling(conn.call("status", {"session_id": sid}))
            set_one_sender(conn, sid, args.sender)
            join(conn, sid)
            status = wait_live(conn, sid)
            address = "{}/{}/node".format(state["slug"], state["project_id"])
            if (status.get("relay") or {}).get("address") != address:
                raise Fail(
                    6, "relay address does not match the enrolled slug and project"
                )
        except Fail as exc:
            raise Fail(
                exc.code,
                exc.text
                + "; an unused root was created and is harmless"
                + " (never run; relay lease ends within 90 s)",
            ) from None
        return sid

    state["session_id"] = with_serve(work)
    save_state(state)
    return SETUP_LINE


def cmd_senders(args):
    if not ADDRESS.fullmatch(args.sender):
        raise Fail(2, "sender must be one exact relay address")
    state = load_state()
    require(state, "session_id")
    sid = state["session_id"]

    def work(conn):
        conn.call("resume", {"session_id": sid})  # no budget fields on resume
        status = wait_idle(conn, sid)
        check_no_ceiling(status)
        set_one_sender(conn, sid, args.sender)
        wait_live(conn, sid)

    with_serve(work)
    return SETUP_LINE


# launchd


def domain():
    return f"gui/{os.getuid()}"


def plist_path():
    return LAUNCH_AGENTS / (LABEL + ".plist")


def launchd():
    result = run(["launchctl", "print", f"{domain()}/{LABEL}"])
    out = result.stdout or ""
    exit_code = re.search(r"last exit code = (\d+)", out)
    disabled = run(["launchctl", "print-disabled", domain()]).stdout or ""
    return {
        "loaded": result.returncode == 0,
        "running": result.returncode == 0
        and re.search(r"\bstate = running\b", out) is not None,
        "last_exit": int(exit_code.group(1)) if exit_code else None,
        "disabled": re.search(rf'"{re.escape(LABEL)}" => (disabled|true)', disabled)
        is not None,
    }


def program_arguments(state):
    """The resident command; with a hub key, run it through run-env hub.env."""
    node = NODE.resolve()
    command = [
        str(node / "current" / ".venv" / "bin" / "zeta"),
        "resident",
        "run",
        "--session",
        state["session_id"],
        "--project",
        state["project_id"],
    ]
    if hub_file().is_file():
        loader = [PYTHON, str(KIT / "node.py"), "run-env", str(node / HUB_FILE)]
        command = [*loader, "--", *command]
    return command


def render_plist(state):
    template = (KIT / (LABEL + ".plist.in")).read_text()
    template = template.replace("{{N}}", escape(str(NODE.resolve())))
    args = "\n".join(
        f"    <string>{escape(arg)}</string>" for arg in program_arguments(state)
    )
    return template.replace("{{ARGS}}", args)


def write_plist(state):
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    write_private(plist_path(), render_plist(state))
    if run(["plutil", "-lint", plist_path()]).returncode != 0:
        raise Fail(1, "plutil rejected the LaunchAgent")


def cmd_start(args):
    state = load_state()
    require(state, "session_id", "project_id")
    if not HEX32.fullmatch(state["session_id"]):
        raise Fail(1, "node.json has a bad session id")
    write_plist(state)
    if run(["launchctl", "enable", f"{domain()}/{LABEL}"]).returncode != 0:
        raise Fail(1, "launchctl enable failed")
    loaded = launchd()["loaded"]
    if (
        not loaded
        and run(["launchctl", "bootstrap", domain(), plist_path()]).returncode != 0
    ):
        raise Fail(1, "launchctl bootstrap failed")
    return "launchd=started"


def cmd_stop(args):
    if launchd()["loaded"]:
        run(["launchctl", "bootout", f"{domain()}/{LABEL}"])
        if launchd()["loaded"]:  # an already unloaded job counts as stopped
            raise Fail(1, "launchctl bootout failed")
    if run(["launchctl", "disable", f"{domain()}/{LABEL}"]).returncode != 0:
        raise Fail(1, "launchctl disable failed")
    return "launchd=disabled"


# shared MCP gateway (hub)

HUB_FILE = "hub.env"
HUB_NAME = "hub"
HUB_ENV = "HUB_KEY"
HUB_HEADER = "Authorization=Bearer ${HUB_KEY}"  # zeta resolves it from the env
HUB_TIMEOUT = 15
HUB_MAX_REPLY = 4 * 1024 * 1024
ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")


def hub_file():
    return path(HUB_FILE)


def is_loopback(host):
    host = (host or "").lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def hub_origin(value):
    """An https origin without a path, or http on loopback."""
    bad = Fail(2, "use an https origin without a path, or http on loopback")
    if not value or any(c in value for c in "?#\\@ ") or not value.isprintable():
        raise bad
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise bad from None
    if not url.hostname or url.path not in ("", "/") or port == 0:
        raise bad
    if url.scheme == "https" or (url.scheme == "http" and is_loopback(url.hostname)):
        return value.rstrip("/")
    raise bad


class NoRedirect(HTTPRedirectHandler):
    # never send the code or the key to another origin
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DirectLoopback(ProxyHandler):
    def proxy_open(self, req, proxy, type):
        if is_loopback(urlsplit(req.full_url).hostname):
            return None
        return super().proxy_open(req, proxy, type)


def hub_request(origin, method, api_path, key=None, payload=None):
    """One gateway request: (status, JSON body or None). Raises OSError offline."""
    headers = {"Accept": "application/json"}
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = Request(
        origin + "/mcp/api" + api_path, data=data, headers=headers, method=method
    )
    try:
        try:
            response = build_opener(NoRedirect(), DirectLoopback()).open(
                request, timeout=HUB_TIMEOUT
            )
        except HTTPError as exc:
            response = exc
        with response:
            status, raw = response.status, response.read(HUB_MAX_REPLY + 1)
    except (URLError, http.client.HTTPException) as exc:
        raise OSError("gateway unreachable") from exc
    try:
        body = json.loads(raw) if raw and len(raw) <= HUB_MAX_REPLY else None
    except ValueError:
        body = None
    return status, body if isinstance(body, dict) else None


def valid_key(key):
    return (
        isinstance(key, str)
        and 20 <= len(key) <= 128
        and key.isascii()
        and (key.isprintable() and " " not in key)
    )


def read_env_file(file):
    """NAME=value lines of an owner-only regular file; never follows a symlink."""
    try:
        fd = os.open(str(file), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise Fail(1, "env file missing, a symlink, or unreadable") from None
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise Fail(1, "env file must be a regular 0600 file of this user")
        text = stream.read()
    values = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or not ENV_NAME.fullmatch(name):
            raise Fail(1, "env file has a malformed line")
        values[name] = value
    return values


def cmd_run_env(args):
    """Exec the command with the names of one env file added; prints nothing."""
    command = list(args.argv)
    if command[:1] == ["--"]:
        command.pop(0)
    if not command:
        raise Fail(2, "run-env needs a command after --")
    env = dict(os.environ)
    env.update(read_env_file(args.file))
    os.execvpe(command[0], command, env)


def hub_state():
    """absent | unauthorized | unreachable | ok tools=<n>, from one tool listing."""
    origin = load_state().get("hub_server")
    if not origin or not (hub_file().is_file() or hub_file().is_symlink()):
        return "absent"
    try:
        key = read_env_file(hub_file()).get(HUB_ENV)
    except Fail:
        key = None
    if not valid_key(key):
        return "unauthorized"  # the resident cannot use this file either
    try:
        status, body = hub_request(origin, "GET", "/tools", key=key)
    except OSError:
        return "unreachable"
    if status in (401, 403):
        return "unauthorized"
    tools = (body or {}).get("tools")
    if status != 200 or not isinstance(tools, list):
        return "unreachable"
    return f"ok tools={len(tools)}"


def read_code():
    if sys.stdin.isatty():
        return getpass.getpass("enrollment code from /mcp: ").strip()
    return sys.stdin.readline().strip()


def zeta_hub_remove():
    result = zeta("mcp", "remove", HUB_NAME, "--scope", "user")
    if result.returncode != 0 and "unknown MCP server" not in (result.stderr or ""):
        raise Fail(1, "zeta mcp remove failed")


def zeta_hub_add(origin):
    zeta_hub_remove()  # zeta refuses to add a name it already has
    result = zeta(
        "mcp",
        "add",
        HUB_NAME,
        "--scope",
        "user",
        "--url",
        origin + "/mcp/api/mcp",
        "--header",
        HUB_HEADER,
    )
    if result.returncode != 0:
        raise Fail(1, "zeta mcp add failed")


def reload_job():
    """Render the plist again; restart a loaded job so it gets the new env."""
    state = load_state()
    if not (plist_path().exists() and state.get("session_id")):
        return
    if launchd()["loaded"]:
        cmd_stop(None)
        cmd_start(None)
    else:
        write_plist(state)


def cmd_hub(args):
    state = load_state()
    if args.remove:
        if zeta_bin().is_file():
            zeta_hub_remove()
        if hub_file().is_file() or hub_file().is_symlink():
            hub_file().unlink()
        state.pop("hub_server", None)
        save_state(state)
        reload_job()
        return "hub=absent"
    if not args.server:
        raise Fail(2, "hub needs --server <origin> or --remove")
    origin = hub_origin(args.server)
    name = args.name or state.get("slug")
    if not name or not SLUG.fullmatch(name):
        raise Fail(2, "hub needs --name of 1-32 [a-z0-9-] (default: the relay slug)")
    if not zeta_bin().is_file():
        raise Fail(1, "zeta is not installed; run install first")
    code = read_code()
    if not code:
        raise Fail(2, "no enrollment code given")
    try:
        status, body = hub_request(
            origin, "POST", "/enroll", payload={"code": code, "name": name}
        )
    except OSError:
        raise Fail(1, "hub enroll failed: gateway unreachable") from None
    key = (body or {}).get("key")
    if not 200 <= status < 300 or not valid_key(key):
        raise Fail(1, f"hub enroll failed (HTTP {status}); create a new code on /mcp")
    if hub_file().is_symlink() or hub_file().is_dir():
        raise Fail(1, "~/.nm-node/hub.env is not a regular file; move it aside")
    write_private(hub_file(), f"{HUB_ENV}={key}\n")
    state["hub_server"] = origin
    save_state(state)
    zeta_hub_add(origin)
    reload_job()
    return "hub=" + hub_state()


def limit_text(value):
    return "null" if value in (None, NO_CEILING) else str(value)


def check_status():
    """Return (ok, line) from launchd and zeta resident health."""
    state = load_state()
    require(state, "session_id")
    job = launchd()
    if job["running"]:
        launch = "running"
    elif job["loaded"] and job["last_exit"] in STRUCTURAL_EXITS:
        launch = "structural"
    elif job["disabled"]:
        launch = "disabled"
    else:
        launch = "stopped"
    result = zeta("resident", "health", "--session", state["session_id"], timeout=30)
    try:
        health = json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        health = None
    hub = hub_state()
    if not isinstance(health, dict):
        return False, f"launchd={launch} health=unavailable hub={hub}"
    process = (health.get("process") or {}).get("state")
    relay = (health.get("relay") or {}).get("state")
    provider = (health.get("provider") or {}).get("state")
    assignments = health.get("assignments") or {}
    tokens = health.get("tokens") or {}
    deferred = health.get("deferred_assignments", 0)
    line = (
        "launchd={} state={} relay={} provider={} assignment_limit={} token_limit={} "
        "used={} deferred={} hub={}".format(
            launch,
            process,
            relay,
            provider,
            limit_text(assignments.get("limit")),
            limit_text(tokens.get("limit")),
            assignments.get("used"),
            deferred,
            hub,
        )
    )
    ok = (
        launch == "running"
        and process == "ready"
        and relay == "live"
        and provider in ("ready", "unknown")
        and assignments.get("limit", 0) in (None, NO_CEILING)
        and tokens.get("limit", 0) in (None, NO_CEILING)
        and deferred == 0
    )
    return ok, line


def cmd_status(args):
    ok, line = check_status()
    if line.endswith(" hub=unauthorized"):  # a revoked key: run hub again
        ok = False
    if not ok:
        if line.startswith("launchd=structural"):
            line += "\naction: node.py stop, then report"
        raise Fail(1, line)
    return line


def wait_status(seconds=90):
    deadline = time.monotonic() + seconds
    while True:
        ok, line = check_status()
        if ok or time.monotonic() >= deadline:
            return ok, line
        time.sleep(5)


# upgrade and uninstall


def cmd_upgrade(args):
    require_host()
    state = load_state()
    require(state, "session_id", "provider")
    storage_epoch, advance_from, _ = pin_constants()
    epoch = home_epoch()
    if epoch is None or epoch < advance_from or epoch > storage_epoch:
        raise Fail(1, f"node home epoch is outside {advance_from}..{storage_epoch}")
    old = current_release()
    if old is None:
        raise Fail(1, "no current release; run install")
    backup_name = f"home.bak-{epoch}"
    backup = path(backup_name)
    if epoch < storage_epoch and (backup.exists() or backup.is_symlink()):
        raise Fail(1, f"~/.nm-node/{backup_name} already exists; move it aside first")
    new = build_release(pinned_sha())
    cmd_stop(args)
    if epoch < storage_epoch:
        shutil.copytree(str(path("home")), str(backup), symlinks=True)
        advance = run(
            [
                zeta_bin(new),
                "storage-format",
                "advance",
                "--expected-epoch",
                epoch,
                "--target-epoch",
                storage_epoch,
            ],
            env=zeta_env(),
        )
        if advance.returncode != 0:
            shutil.rmtree(str(path("home")))
            shutil.copytree(str(backup), str(path("home")), symlinks=True)
            cmd_start(args)
            raise Fail(
                1,
                "storage-format advance failed; old release restarted; "
                f"leftover backup at ~/.nm-node/{backup_name}",
            )
    point_current(new)
    write_private(path("work", "AGENTS.md"), render_rules(state.get("roots") or []))
    cmd_start(args)
    ok, line = wait_status()
    if ok:
        return f"upgrade ok zeta={new.name[:9]}\n{line}"
    cmd_stop(args)
    point_current(old)
    if epoch < storage_epoch:
        failed = path(f"home.failed-{int(time.time())}")
        path("home").rename(failed)
        shutil.copytree(str(backup), str(path("home")), symlinks=True)
    cmd_start(args)
    raise Fail(1, f"upgrade failed and rolled back: {line}")


def cmd_update(args):
    """Check out <sha> in the kit checkout, then run upgrade from its new node.py."""
    sha = args.sha
    if not HEX40.fullmatch(sha):
        raise Fail(2, "update needs a full 40-hex commit sha")
    # Untracked files count too: they would survive the checkout and run.
    if git(REPO, "status", "--porcelain", "--untracked-files=all"):
        raise Fail(1, "the kit checkout has local changes; clean them first")
    git(REPO, "fetch", "origin")
    if run(["git", "-C", REPO, "cat-file", "-e", sha + "^{commit}"]).returncode != 0:
        raise Fail(1, "commit not found in the kit checkout after fetch")
    git(REPO, "checkout", "--quiet", "--detach", sha)
    print(f"update checkout={sha[:9]}", flush=True)
    python = sys.executable or "/usr/bin/python3"
    os.execv(python, [python, str(KIT / "node.py"), "upgrade"])


def cmd_uninstall(args):
    cmd_stop(args)
    if plist_path().exists():
        plist_path().unlink()
    state = load_state()
    note = ""
    if state.get("provider") and zeta_bin().is_file():
        account = "{}:{}".format(ACCOUNT_PROVIDERS[state["provider"]], ACCOUNT)
        if zeta("accounts", "logout", account).returncode != 0:
            note = " logout=failed"
    if args.purge:
        shutil.rmtree(str(NODE))
        return "uninstalled purged" + note
    return "uninstalled" + note


def parser():
    top = argparse.ArgumentParser(prog="node.py", description=__doc__.split("\n")[0])
    sub = top.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight", help="read-only host checks")
    sub.add_parser("install", help="build the zeta release at zeta.rev")
    init = sub.add_parser("init", help="write the node home, rules, and project")
    init.add_argument("--roots", nargs="*", default=[], help="allowed directories")
    init.add_argument("--provider", choices=sorted(SETTINGS), default="claude")
    init.add_argument(
        "--keep-in-backups", action="store_true", help="skip the Time Machine exclusion"
    )
    sub.add_parser(
        "login", help="interactive provider sign-in into the node account store"
    )
    enroll = sub.add_parser("enroll", help="enroll this machine in the relay")
    enroll.add_argument("--slug", required=True)
    enroll.add_argument("--server", required=True, help="relay https origin")
    setup = sub.add_parser(
        "setup", help="create the root with one trusted sender and join"
    )
    setup.add_argument("--sender", required=True, help="the one hosted relay address")
    senders = sub.add_parser(
        "senders", help="replace the one trusted sender on the root"
    )
    senders.add_argument("--sender", required=True, help="the one hosted relay address")
    hub = sub.add_parser("hub", help="use the shared MCP gateway as zeta server hub")
    hub.add_argument("--server", help="gateway https origin")
    hub.add_argument("--name", help="client name on /mcp (default: the relay slug)")
    hub.add_argument(
        "--remove", action="store_true", help="remove hub and delete the key"
    )
    run_env = sub.add_parser(
        "run-env", help="exec a command with the names of one 0600 env file"
    )
    run_env.add_argument("file")
    run_env.add_argument("argv", metavar="command", nargs=argparse.REMAINDER)
    sub.add_parser("start", help="enable and load the LaunchAgent")
    sub.add_parser("stop", help="unload and disable the LaunchAgent")
    sub.add_parser("status", help="launchd state and resident health")
    sub.add_parser("upgrade", help="move to the zeta.rev of this checkout")
    update = sub.add_parser(
        "update", help="check out a kit commit, then upgrade with its node.py"
    )
    update.add_argument("sha", help="full 40-hex commit sha")
    uninstall = sub.add_parser(
        "uninstall", help="stop, remove the LaunchAgent, log out"
    )
    uninstall.add_argument(
        "--purge", action="store_true", help="also delete ~/.nm-node"
    )
    return top


COMMANDS = {
    "preflight": cmd_preflight,
    "install": cmd_install,
    "init": cmd_init,
    "login": cmd_login,
    "enroll": cmd_enroll,
    "setup": cmd_setup,
    "senders": cmd_senders,
    "hub": cmd_hub,
    "run-env": cmd_run_env,
    "start": cmd_start,
    "stop": cmd_stop,
    "status": cmd_status,
    "upgrade": cmd_upgrade,
    "update": cmd_update,
    "uninstall": cmd_uninstall,
}


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        print(COMMANDS[args.command](args))
    except Fail as exc:
        print(exc.text, file=sys.stderr)
        return exc.code
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"{args.command} failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
