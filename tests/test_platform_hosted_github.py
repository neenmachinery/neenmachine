"""NM-300: the hosted agent's own GitHub token, its setter, and its scoping."""

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import ClassVar
from unittest.mock import Mock

import pytest
from nm_core import agent_github
from nm_core.agent import zeta_environment
from nm_platform import cli, doctor, hosted_github

TOKEN = "github_pat_" + "Q7" * 41
OLD = "github_pat_" + "Z9" * 41
REPO_PATH = "/repos/neenmachinery/neenmachine"


class FakeConnection:
    """api.github.com over HTTPS: records every request, answers from `replies`."""

    requests: ClassVar[list] = []
    replies: ClassVar[dict] = {}

    def __init__(self, host, timeout):
        self.host = host

    def request(self, method, path, headers):
        type(self).requests.append((self.host, method, path, headers))
        self.path = path

    def getresponse(self):
        status, body = type(self).replies[self.path]
        return Mock(status=status, read=lambda _limit: json.dumps(body).encode())

    def close(self):
        pass


@pytest.fixture
def github(monkeypatch):
    FakeConnection.requests = []
    FakeConnection.replies = {
        "/user": (200, {"login": "octo-bot", "id": 42}),
        REPO_PATH: (200, {"permissions": {"push": True, "pull": True}}),
    }
    monkeypatch.setattr(hosted_github.http.client, "HTTPSConnection", FakeConnection)
    return FakeConnection


@pytest.fixture
def deploy(monkeypatch, tmp_path):
    home = tmp_path.resolve()
    repo = home / "fun/machine/.worktrees/deploy"
    repo.mkdir(parents=True)
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(cli, "load_env", Mock())
    monkeypatch.setenv("NM_HOME", str(repo))
    monkeypatch.setenv("NM_DATA_DIR", str(repo / "data"))
    (repo / "data/agent").mkdir(parents=True, mode=0o700)
    return repo / "data"


def _run(monkeypatch, argv, stdin):
    monkeypatch.setattr(sys, "argv", ["nm", *argv])
    monkeypatch.setattr(sys, "stdin", stdin)
    return cli.main()


@pytest.mark.parametrize(
    "argv",
    [
        ["agent-github-token", TOKEN],
        ["agent-github-token", f"--token={TOKEN}"],
        ["agent-github-token", "--", TOKEN],
    ],
)
def test_the_setter_refuses_argv_without_echoing_it(monkeypatch, capsys, argv):
    with pytest.raises(SystemExit) as exit:
        _run(monkeypatch, argv, io.StringIO(""))
    out, err = capsys.readouterr()
    assert exit.value.code == 2
    assert "never pass tokens on the command line" in err
    assert "Q7Q7" not in out + err, "a rejected argument is never echoed"


def test_the_setter_saves_a_checked_token_with_get_only_calls(
    monkeypatch, capsys, deploy, github
):
    folder = agent_github.directory(deploy)
    folder.mkdir(mode=0o700)
    (folder / "token").write_text(OLD)
    (folder / "token").chmod(0o600)

    assert _run(monkeypatch, ["agent-github-token"], io.StringIO(TOKEN + "\n")) == 0

    out, err = capsys.readouterr()
    assert out == "agent: saved the GitHub token; run bin/nm up agent to use it\n"
    assert err == ""
    assert [(h, m, p) for h, m, p, _ in github.requests] == [
        ("api.github.com", "GET", "/user"),
        ("api.github.com", "GET", REPO_PATH),
    ], "validation is GET-only against the GitHub API"
    assert all(h["Authorization"] == f"Bearer {TOKEN}" for *_, h in github.requests)
    assert (folder / "token").read_text() == TOKEN, "an old token is replaced"
    assert json.loads((folder / "identity.json").read_text()) == {
        "login": "octo-bot",
        "id": 42,
    }
    for name in ("token", "identity.json"):
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert sorted(p.name for p in folder.iterdir()) == ["identity.json", "token"], (
        "no temporary file is left behind"
    )


def test_the_setter_reads_a_tty_with_a_hidden_prompt(
    monkeypatch, capsys, deploy, github
):
    stdin = Mock(isatty=lambda: True)
    prompt = Mock(return_value=TOKEN)
    monkeypatch.setattr(cli.getpass, "getpass", prompt)
    assert _run(monkeypatch, ["agent-github-token"], stdin) == 0
    assert prompt.call_count == 1
    stdin.readline.assert_not_called()
    assert "Q7Q7" not in "".join(capsys.readouterr())


@pytest.mark.parametrize(
    ("value", "replies", "message"),
    [
        ("ghp_" + "Q7" * 18, {}, "fine-grained personal access token"),
        (TOKEN + " extra", {}, "fine-grained personal access token"),
        (TOKEN, {"/user": (401, {"message": "Bad credentials"})}, "HTTP 401"),
        (TOKEN, {REPO_PATH: (404, {})}, "cannot read"),
        (TOKEN, {REPO_PATH: (200, {"permissions": {"push": False}})}, "cannot push"),
    ],
)
def test_a_refused_token_is_never_written_or_printed(
    monkeypatch, capsys, deploy, github, value, replies, message
):
    github.replies |= replies
    assert _run(monkeypatch, ["agent-github-token"], io.StringIO(value + "\n")) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert message in err
    assert "Q7Q7" not in out + err
    assert not (agent_github.directory(deploy) / "token").exists()


def test_a_network_failure_does_not_leak_the_token(monkeypatch, capsys, deploy):
    def refuse(*_args, **_kwargs):
        raise ConnectionRefusedError(f"refused {TOKEN}")

    monkeypatch.setattr(FakeConnection, "getresponse", refuse)
    monkeypatch.setattr(hosted_github.http.client, "HTTPSConnection", FakeConnection)
    assert _run(monkeypatch, ["agent-github-token"], io.StringIO(TOKEN + "\n")) == 1
    out, err = capsys.readouterr()
    assert err == "nm: could not reach GitHub\n"
    assert "Q7Q7" not in out + err


def _saved(tmp_path, token=TOKEN, mode=0o600):
    """The data dir of a saved token."""
    data = tmp_path / "data"
    folder = agent_github.directory(data)
    folder.mkdir(parents=True, mode=0o700)
    (folder / "token").write_text(token)
    (folder / "token").chmod(mode)
    return data


@pytest.mark.parametrize(
    ("request_lines", "answers"),
    [
        (
            ["protocol=https", "host=github.com", "path=neenmachinery/neenmachine.git"],
            True,
        ),
        (["protocol=https", "host=github.com", "path=neenmachinery/neenmachine"], True),
        (["protocol=https", "host=github.com"], False),
        (["protocol=https", "host=github.com", "path=neenmachinery/other.git"], False),
        (["protocol=https", "host=github.com", "path=other/neenmachine.git"], False),
        (
            [
                "protocol=https",
                "host=github.com",
                "path=neenmachinery/neenmachine.git/x",
            ],
            False,
        ),
        (
            ["protocol=http", "host=github.com", "path=neenmachinery/neenmachine.git"],
            False,
        ),
        (
            [
                "protocol=https",
                "host=gist.github.com",
                "path=neenmachinery/neenmachine.git",
            ],
            False,
        ),
        (
            [
                "protocol=https",
                "host=github.com:443",
                "path=neenmachinery/neenmachine.git",
            ],
            False,
        ),
        (
            [
                "protocol=https",
                "host=example.com",
                "path=neenmachinery/neenmachine.git",
            ],
            False,
        ),
    ],
)
def test_the_credential_helper_answers_only_for_the_code_repository(
    tmp_path, request_lines, answers
):
    data = _saved(tmp_path)
    stream = io.StringIO("\n".join(request_lines) + "\n\n")
    answer = hosted_github.credential(data, "get", stream)
    if answers:
        assert answer == f"username=x-access-token\npassword={TOKEN}\n"
    else:
        assert answer == ""


def test_the_credential_helper_answers_nothing_else(tmp_path):
    request = "protocol=https\nhost=github.com\npath=neenmachinery/neenmachine.git\n\n"
    data = _saved(tmp_path)
    for operation in ("store", "erase", ""):
        assert hosted_github.credential(data, operation, io.StringIO(request)) == ""
    shared = _saved(tmp_path / "shared", mode=0o644)
    assert hosted_github.credential(shared, "get", io.StringIO(request)) == "", (
        "a group- or world-readable token file is not used"
    )
    assert (
        hosted_github.credential(tmp_path / "none", "get", io.StringIO(request)) == ""
    )


def test_hosted_gh_gets_only_the_saved_token_and_refuses_auth(
    tmp_path, monkeypatch, capsys
):
    data = _saved(tmp_path)
    folder = agent_github.directory(data)
    real = tmp_path / "real"
    real.mkdir()
    (real / "gh").write_text("#!/bin/sh\n")
    (real / "gh").chmod(0o755)
    (folder / "bin").mkdir()
    (folder / "bin/gh").write_text("#!/bin/sh\n")
    (folder / "bin/gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder / 'bin'}:{real}")
    monkeypatch.setenv("GITHUB_TOKEN", "operator-token")
    monkeypatch.setenv("GH_TOKEN", "operator-token")
    calls = []
    monkeypatch.setattr(hosted_github.os, "execve", lambda *args: calls.append(args))

    for args in (["auth", "token"], ["auth", "status", "--show-token"]):
        assert hosted_github.gh(data, args) == 2
    assert calls == []
    assert TOKEN not in "".join(capsys.readouterr())

    hosted_github.gh(data, ["pr", "view", "1"])
    [(program, argv, env)] = calls
    assert program == str(real / "gh") and argv == [program, "pr", "view", "1"]
    assert env["GH_TOKEN"] == TOKEN and "GITHUB_TOKEN" not in env
    assert os.environ["GH_TOKEN"] == "operator-token", "only the child gets it"

    calls.clear()
    (folder / "token").unlink()
    assert hosted_github.gh(data, ["pr", "view", "1"]) == 1
    assert calls == [], "without the hosted token gh never runs"


def test_doctor_reports_the_token_by_name_only(tmp_path, capsys):
    results = []

    def report(subject, good, success, failure):
        results.append((subject, good))
        print(f"{subject}: {success if good else failure}")

    data = tmp_path / "data"
    doctor._check_agent_github_token(data, report)
    assert results == [], "a missing token is informational"
    folder = agent_github.directory(data)
    folder.mkdir(parents=True, mode=0o700)
    (folder / "token").write_text(TOKEN)
    (folder / "token").chmod(0o600)
    doctor._check_agent_github_token(data, report)
    (folder / "token").chmod(0o644)
    doctor._check_agent_github_token(data, report)
    assert results == [("agent github token", True), ("agent github token", False)]
    out = capsys.readouterr().out
    assert "missing (informational" in out and "unsafe mode 0644" in out
    assert "Q7Q7" not in out and str(tmp_path) not in out


def test_hosted_git_uses_only_the_token_helper_for_the_code_repository(tmp_path):
    """Real git in the hosted environment: no system or other helper runs, and
    the provisioned helper answers only for the code repository."""
    data = tmp_path / "data"
    folder = agent_github.directory(data)
    folder.mkdir(parents=True, mode=0o700)
    (folder / "token").write_text(TOKEN)
    (folder / "token").chmod(0o600)
    (folder / "identity.json").write_text('{"login": "octo-bot", "id": 42}')
    hosted_github.provision(data, Path(sys.executable))
    env = zeta_environment(data)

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
        git("config", "user.email").stdout == "42+octo-bot@users.noreply.github.com\n"
    )
    for url, answers in (
        ("https://github.com/neenmachinery/neenmachine.git", True),
        ("https://github.com/neenmachinery/other.git", False),
        ("https://example.com/neenmachinery/neenmachine.git", False),
    ):
        result = git("credential", "fill", stdin=f"url={url}\n\n")
        assert (f"password={TOKEN}" in result.stdout) is answers, url
        assert (result.returncode == 0) is answers, "no other helper or prompt"

    # The ssh transport is refused before any connection, also through an
    # `insteadOf` rewrite of the code repository (the operator's ssh key and
    # agent are reachable from the host).
    repo = tmp_path / "repo"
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


def test_one_rule_decides_whether_the_token_is_usable(tmp_path):
    """The gate and status (`present`), doctor (`inspect`), and the helper
    (`read`) agree: a token in a shared directory is unusable for all."""
    data = _saved(tmp_path)
    assert agent_github.inspect(data) == [] and agent_github.present(data)
    assert agent_github.read(data) == TOKEN
    agent_github.directory(data).chmod(0o755)
    assert agent_github.inspect(data) == ["its directory is not owner-only (0700)"]
    assert not agent_github.present(data) and agent_github.read(data) is None


def test_save_writes_the_token_before_its_identity(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "agent").mkdir(parents=True)
    written = []
    real = agent_github.replace_file
    monkeypatch.setattr(
        agent_github,
        "replace_file",
        lambda path, content, mode=0o600: (
            written.append(path.name),
            real(path, content, mode),
        ),
    )
    agent_github.save(data, TOKEN, "octo-bot", 42)
    assert written == ["token", "identity.json"]
    assert agent_github.identity(data) == ("octo-bot", 42)
