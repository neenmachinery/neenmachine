"""NM-300 / NM-305: the hosted agent's git and gh take the operator's GitHub token
from the accounts broker at call time, only for github.com over https."""

import io
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from nm_core import accounts
from nm_core.agent import github_directory, github_state, zeta_environment
from nm_platform import hosted_github

# Shaped like a classic token; planted to prove where it goes and where it never goes.
TOKEN = "ghp_" + "Q7" * 18
IDENTITY = {"login": "octo-user", "id": 42}


class _Broker(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def _answer(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        server = self.server
        server.asked.append(("GET", self.path, self.headers.get("X-NM-Client"), None))
        connections = [
            {"provider": "github", "status": "connected", "identity": IDENTITY}
        ] * server.connected
        self._answer(200, {"key": "ok", "connections": connections})

    def do_POST(self):
        server = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server.asked.append(("POST", self.path, self.headers.get("X-NM-Client"), body))
        if not server.connected:
            return self._answer(404, {"error": "not_connected"})
        self._answer(
            200,
            {
                "access_token": TOKEN,
                "expires_at": None,
                "scopes": ["repo"],
                "account": "octo-user",
            },
        )


@pytest.fixture
def broker():
    """A stand-in broker on a short private socket under `<data>/accounts/`."""
    root = Path(tempfile.mkdtemp(prefix="nm-gh-"))
    data = root / "data"
    (data / "agent").mkdir(parents=True, mode=0o700)
    (data / "accounts").mkdir(mode=0o700)
    server = socketserver.ThreadingUnixStreamServer(
        str(data / "accounts" / accounts.SOCKET_NAME), _Broker
    )
    server.daemon_threads = True
    server.asked, server.connected, server.data = [], 1, data
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    accounts._cache.clear()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        accounts._cache.clear()
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.parametrize(
    ("request_lines", "answers"),
    [
        (
            ["protocol=https", "host=github.com", "path=neenmachinery/neenmachine.git"],
            True,
        ),
        (["protocol=https", "host=github.com", "path=other/project.git"], True),
        (["protocol=https", "host=github.com"], True),
        (["protocol=http", "host=github.com", "path=other/project.git"], False),
        (["host=github.com"], False),
        (["protocol=https", "host=gist.github.com"], False),
        (["protocol=https", "host=github.com:443"], False),
        (["protocol=https", "host=example.com", "path=other/project.git"], False),
    ],
)
def test_the_credential_helper_answers_only_for_github_over_https(
    broker, request_lines, answers
):
    stream = io.StringIO("\n".join(request_lines) + "\n\n")
    answer = hosted_github.credential(broker.data, "get", stream)
    if answers:
        assert answer == f"username=x-access-token\npassword={TOKEN}\n"
        assert [(m, p, c, b) for m, p, c, b in broker.asked] == [
            (
                "POST",
                "/v1/token",
                "agent",
                {"client": "agent", "provider": "github", "purpose": "write"},
            )
        ]
    else:
        assert answer == ""
        assert broker.asked == [], "no token is asked for another host or protocol"


def test_the_credential_helper_answers_nothing_else(broker, tmp_path):
    request = "protocol=https\nhost=github.com\npath=neenmachinery/neenmachine.git\n\n"
    for operation in ("store", "erase", ""):
        assert (
            hosted_github.credential(broker.data, operation, io.StringIO(request)) == ""
        )
    broker.connected = 0
    assert hosted_github.credential(broker.data, "get", io.StringIO(request)) == ""
    assert hosted_github.credential(tmp_path, "get", io.StringIO(request)) == "", (
        "no broker: no answer"
    )


def test_hosted_gh_gets_the_broker_token_in_its_child_only_and_refuses_auth(
    broker, tmp_path, monkeypatch, capsys
):
    folder = github_directory(broker.data)
    real = tmp_path / "real"
    real.mkdir()
    (real / "gh").write_text("#!/bin/sh\n")
    (real / "gh").chmod(0o755)
    (folder / "bin").mkdir(parents=True)
    (folder / "bin/gh").write_text("#!/bin/sh\n")
    (folder / "bin/gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder / 'bin'}:{real}")
    monkeypatch.setenv("GITHUB_TOKEN", "operator-token")
    monkeypatch.setenv("GH_TOKEN", "operator-token")
    calls = []
    monkeypatch.setattr(hosted_github.os, "execve", lambda *args: calls.append(args))

    for args in (["auth", "token"], ["auth", "status", "--show-token"]):
        assert hosted_github.gh(broker.data, args) == 2
    assert calls == [] and broker.asked == []

    hosted_github.gh(broker.data, ["pr", "view", "1"])
    [(program, argv, env)] = calls
    assert program == str(real / "gh") and argv == [program, "pr", "view", "1"]
    assert env["GH_TOKEN"] == TOKEN and "GITHUB_TOKEN" not in env
    assert os.environ["GH_TOKEN"] == "operator-token", "only the child gets it"
    assert broker.asked[0][3]["purpose"] == "write"

    calls.clear()
    accounts._cache.clear()
    broker.connected = 0
    assert hosted_github.gh(broker.data, ["pr", "view", "1"]) == 1
    assert calls == [], "without a GitHub connection gh never runs"
    assert TOKEN not in "".join(capsys.readouterr())


def test_github_state_reads_connection_metadata_only(broker, tmp_path):
    assert github_state(broker.data) == "connected"
    broker.connected = 2
    assert github_state(broker.data) == "missing", "several accounts: none is chosen"
    broker.connected = 0
    assert github_state(broker.data) == "missing"
    assert github_state(tmp_path) == "unavailable"
    assert all(method == "GET" for method, *_ in broker.asked), "never a token"


def test_hosted_git_uses_only_the_broker_helper_for_github(broker):
    """Real git in the hosted environment: no system or other helper runs, the
    provisioned helper (a separate `python -I` process) asks the broker and answers
    only for github.com over https, and the author is the connected account."""
    data = broker.data
    folder = github_directory(data)
    hosted_github.provision(data, Path(sys.executable))
    env = zeta_environment(data)
    assert TOKEN not in json.dumps(env)
    assert TOKEN not in "".join(
        path.read_text() for path in folder.rglob("*") if path.is_file()
    ), "provisioning writes no token"

    def git(*args, stdin=None):
        return subprocess.run(
            ["git", *args],
            check=False,
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=30,
        )

    helpers = git("config", "--get-all", "credential.helper").stdout.splitlines()
    assert helpers[-2:] == ["", f"!{folder / 'bin/git-credential-nm'}"]
    assert (
        git("config", "user.email").stdout == "42+octo-user@users.noreply.github.com\n"
    )
    for url, answers in (
        ("https://github.com/neenmachinery/neenmachine.git", True),
        ("https://github.com/other/project.git", True),
        ("http://github.com/neenmachinery/neenmachine.git", False),
        ("https://example.com/neenmachinery/neenmachine.git", False),
    ):
        result = git("credential", "fill", stdin=f"url={url}\n\n")
        assert (f"password={TOKEN}" in result.stdout) is answers, url
        assert (result.returncode == 0) is answers, "no other helper or prompt"

    # The ssh transport is refused before any connection, also through an
    # `insteadOf` rewrite of the code repository (the operator's ssh key and
    # agent are reachable from the host).
    repo = data / "repo"
    assert git("init", "-q", str(repo)).returncode == 0
    assert (
        git("-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x").returncode == 0
    )
    for args in (
        ("-C", str(repo), "fetch", "git@github.com:neenmachinery/neenmachine.git"),
        ("-C", str(repo), "push", "ssh://git@github.com/neenmachinery/x.git", "HEAD"),
        (
            "-C",
            str(repo),
            "-c",
            "url.git@github.com:.insteadOf=https://github.com/",
            "push",
            "https://github.com/neenmachinery/neenmachine.git",
            "HEAD",
        ),
    ):
        result = git(*args)
        assert result.returncode != 0, args
        assert "transport 'ssh' not allowed" in result.stderr, args


def test_without_a_connection_commits_get_no_author(broker):
    broker.connected = 0
    hosted_github.provision(broker.data, Path(sys.executable))
    text = (github_directory(broker.data) / "gitconfig").read_text()
    assert text == "[user]\n\tuseConfigOnly = true\n"


def test_code_flow_status_names_states_only(broker, monkeypatch, caplog):
    from nm_platform.agent_status import code_flow_state
    from nm_svc_agent import code_flow, main_service

    monkeypatch.setattr(main_service, "data_dir", lambda: broker.data)
    monkeypatch.setattr(code_flow, "data_dir", lambda: broker.data)
    accounts.token(
        "agent", "github", "write", at=broker.data / "accounts" / "broker.sock"
    )
    status = main_service._code_flow_status(True)
    assert status == {"engine": "ready", "github": "connected", "state": "ready"}
    assert code_flow.gate_open(True) is True
    broker.connected = 0
    status = main_service._code_flow_status(True)
    assert code_flow_state({"code_flow": status}) == (
        "unavailable (engine ready, github missing)"
    )
    assert code_flow.gate_open(True) is False
    assert TOKEN not in json.dumps(status) + caplog.text
    assert "octo-user" not in json.dumps(status), "not even the account"
