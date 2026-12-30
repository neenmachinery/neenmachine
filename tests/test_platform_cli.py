import io
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from unittest.mock import Mock, call

import pytest
from nm_core import config
from nm_core.manifest import Manifest
from nm_platform import cli
from nm_platform.scratch import scratch_gateway


def test_agents_operations_match_cli(monkeypatch):
    instructions = (cli.REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "origin/dev" not in instructions and "against `dev`" not in instructions, (
        "use main for deploys and PRs in AGENTS.md"
    )
    assert not re.search(
        r"\btailscale[ \t]+(?:serve|funnel)\b", instructions, re.IGNORECASE
    ), "use bin/nm for tailnet operations in AGENTS.md"
    commands = set(re.findall(r"\bbin/nm ([a-z][a-z0-9-]*)\b", instructions))
    assert {"backup", "doctor", "expose", "unexpose"} <= commands
    for command in sorted(commands):
        monkeypatch.setattr(sys, "argv", ["nm", command, "--help"])
        with pytest.raises(SystemExit) as result:
            cli.main()
        assert result.value.code == 0, (
            f"AGENTS.md names unknown command: bin/nm {command}"
        )


def test_agents_documents_vault_runbook_matches_cli_and_has_no_recovery_sample(
    monkeypatch,
):
    instructions = (cli.REPO / "AGENTS.md").read_text(encoding="utf-8")
    claude_path = cli.REPO / "CLAUDE.md"
    assert (
        claude_path.is_symlink()
        and claude_path.resolve() == (cli.REPO / "AGENTS.md").resolve()
    )
    assert instructions.count("\n## documents vault\n") == 1
    assert not re.search(r"nm-doc-key-v1:[0-9a-fA-F]{4,}", instructions), (
        "AGENTS.md must never include a sample recovery key value"
    )
    actions = set(re.findall(r"\bbin/nm documents-key ([a-z-]+)\b", instructions))
    assert {"status", "init", "restore", "acknowledge-recovery"} <= actions
    for action in sorted(actions):
        monkeypatch.setattr(sys, "argv", ["nm", "documents-key", action, "--help"])
        with pytest.raises(SystemExit) as result:
            cli.main()
        assert result.value.code == 0, (
            f"AGENTS.md names unknown documents-key action: {action}"
        )


@pytest.fixture
def fake_serve(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli, "REPO", tmp_path)
    monkeypatch.setattr(config, "DEPLOY", Path())
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    for key in ("NM_TAILSCALE", "NM_GATEWAY_PORT", "NM_PAGES_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://node.example.invalid:10000")
    monkeypatch.setattr(
        cli, "discover", lambda _: [Manifest("artifacts", "/artifacts", 8102, tmp_path)]
    )
    execute = Mock()
    monkeypatch.setattr(cli.subprocess, "run", execute)
    monkeypatch.setattr(sys, "argv", ["nm", "expose"])
    return execute


def test_expose_and_unexpose_use_only_tailscale_serve(fake_serve, monkeypatch, capsys):
    default = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    custom = "/example/Tailscale"
    assert cli.main() == 0
    monkeypatch.setenv("NM_TAILSCALE", custom)
    monkeypatch.setenv("NM_GATEWAY_PORT", "8180")
    monkeypatch.setenv("NM_PAGES_PORT", "8181")

    # Reset must still be available if the deployment config is incomplete.
    monkeypatch.delenv("NM_PAGES_ORIGIN")
    monkeypatch.setattr(sys, "argv", ["nm", "unexpose"])
    assert cli.main() == 0
    output = capsys.readouterr().out
    assert "Host-wide Serve reset removed all mappings together" in output
    assert "public agent webhook Funnel (8443)" in output
    assert "bin/nm expose restores them" in output
    assert "Serve configured on the tailnet: gateway (443), pages (10000)" in output

    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://node.example.invalid:10000")

    monkeypatch.setattr(sys, "argv", ["nm", "expose"])
    assert cli.main() == 0
    assert fake_serve.call_args_list == [
        call(
            [exe, "serve", "--bg", f"--https={port}", f"http://127.0.0.1:{target}"],
            check=True,
        )
        if port
        else call([exe, "serve", "reset"], check=True)
        for exe, port, target in [
            (default, None, None),
            (default, 443, 8080),
            (default, 10000, 8081),
            (custom, None, None),
            (custom, None, None),
            (custom, 443, 8180),
            (custom, 10000, 8181),
        ]
    ]


def test_expose_adds_only_the_agent_webhook_funnel(fake_serve, monkeypatch, capsys):
    monkeypatch.setenv("NM_TAILSCALE", "/example/Tailscale")
    monkeypatch.delenv("NM_AGENT_WEBHOOK_PORT", raising=False)
    monkeypatch.setattr(
        cli,
        "discover",
        lambda repo: [
            Manifest("agent", "/agent", 8107, repo),
            Manifest("artifacts", "/artifacts", 8102, repo),
        ],
    )
    assert cli.main() == 0
    exe = "/example/Tailscale"
    assert fake_serve.call_args_list == [
        call([exe, "serve", "reset"], check=True),
        call(
            [exe, "serve", "--bg", "--https=443", "http://127.0.0.1:8080"], check=True
        ),
        call(
            [exe, "serve", "--bg", "--https=10000", "http://127.0.0.1:8081"], check=True
        ),
        call(
            [
                exe,
                "funnel",
                "--bg",
                "--https=8443",
                "--set-path=/webhooks/linq",
                "http://127.0.0.1:8082/webhooks/linq",
            ],
            check=True,
        ),
    ]
    output = capsys.readouterr().out
    assert "Funnel configured publicly: agent webhook (8443, /webhooks/linq only)" in (
        output
    )

    fake_serve.reset_mock()

    def run(command, **_):
        if "funnel" in command:
            raise CalledProcessError(1, command)

    fake_serve.side_effect = run
    assert cli.main() == 1
    err = capsys.readouterr().err
    assert "Funnel HTTPS 8443 /webhooks/linq (agent webhook)" in err
    assert "check Serve status before retrying" in err


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("8080", "NM_AGENT_WEBHOOK_PORT conflicts with NM_GATEWAY_PORT"),
        ("8081", "NM_AGENT_WEBHOOK_PORT conflicts with NM_PAGES_PORT"),
        ("8443", "NM_AGENT_WEBHOOK_PORT conflicts with Serve webhook Funnel HTTPS"),
        ("8102", "artifacts service port conflicts with NM_AGENT_WEBHOOK_PORT"),
        ("0", "NM_AGENT_WEBHOOK_PORT must be a port number"),
    ],
)
def test_expose_preflights_the_webhook_port(
    fake_serve, monkeypatch, capsys, value, message
):
    monkeypatch.delenv("NM_CADDY_ADMIN_PORT")
    monkeypatch.setenv("NM_AGENT_WEBHOOK_PORT", value)
    monkeypatch.setattr(
        cli,
        "discover",
        lambda repo: [
            Manifest("agent", "/agent", 8107, repo),
            Manifest("artifacts", "/artifacts", 8102, repo),
        ],
    )
    assert cli.main() == 1
    assert message in capsys.readouterr().err
    fake_serve.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("NM_GATEWAY_PORT", "2019", "conflicts"),
        ("NM_GATEWAY_PORT", "8102", "artifacts service port conflicts"),
        ("NM_PAGES_PORT", "8080", "NM_GATEWAY_PORT"),
        ("NM_PAGES_PORT", "2019", "NM_CADDY_ADMIN_PORT"),
        ("NM_PAGES_PORT", "8102", "artifacts service port conflicts"),
        ("NM_PAGES_PORT", "443", "Serve gateway HTTPS"),
        ("NM_PAGES_PORT", "10000", "Serve pages HTTPS"),
        ("NM_CADDY_ADMIN_PORT", "8102", "artifacts service port conflicts"),
        ("NM_GATEWAY_PORT", "65536", "NM_GATEWAY_PORT"),
        ("NM_CADDY_ADMIN_PORT", "no", "NM_CADDY_ADMIN_PORT"),
        ("NM_PAGES_PORT", "-1", "NM_PAGES_PORT"),
        ("NM_PAGES_ORIGIN", "", "NM_PAGES_ORIGIN"),
        ("NM_PAGES_ORIGIN", "https://node.example.invalid:8081", "NM_PAGES_ORIGIN"),
    ],
)
def test_expose_preflights_every_mapping(
    fake_serve, monkeypatch, capsys, key, value, message
):
    monkeypatch.delenv("NM_CADDY_ADMIN_PORT")
    monkeypatch.setenv(key, value)
    assert cli.main() == 1
    assert message in capsys.readouterr().err
    fake_serve.assert_not_called()


@pytest.mark.parametrize("failure", ["reset", "--https=443", "--https=10000"])
def test_expose_stops_on_partial_failure(fake_serve, capsys, failure):
    def run(command, **_):
        if failure in command:
            raise CalledProcessError(2, command)

    fake_serve.side_effect = run
    assert cli.main() == 1
    output = capsys.readouterr()
    messages = {
        "reset": "Host-wide Serve reset failed",
        "--https=443": "Serve HTTPS 443 (gateway)",
        "--https=10000": "Serve HTTPS 10000 (pages)",
    }
    assert messages[failure] in output.err
    assert "check Serve status before retrying" in output.err
    assert "Serve configured" not in output.out
    steps = list(messages)
    assert [
        args[0][-2] if "--bg" in args[0] else args[0][-1]
        for args, _ in fake_serve.call_args_list
    ] == steps[: steps.index(failure) + 1]


@pytest.mark.parametrize(
    ("selected", "failure", "expected"),
    [
        ("artifacts", None, ["dashboard", "artifacts", "caddy"]),
        (None, None, ["artifacts", "hello", "dashboard", "caddy"]),
        ("dashboard", None, ["dashboard", "caddy"]),
        ("artifacts", "health", ["dashboard", "artifacts", "caddy"]),
        ("artifacts", "sync", []),
        ("artifacts", "build", []),
        ("agent", "agent-provision", []),
    ],
)
def test_up(monkeypatch, tmp_path, capsys, selected, failure, expected):
    home = tmp_path.resolve()
    repo = home / "repo"
    web = repo / "web"
    dist = web / "dist" / "index.html"
    dist.parent.mkdir(parents=True)
    dist.write_text("old")
    lock = repo / "uv.lock"
    lock.write_text("locked")
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(config, "DEPLOY", Path("repo"))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setenv("NM_HOME", str(repo))
    monkeypatch.setenv("NM_DATA_DIR", str(repo / "data"))
    monkeypatch.setenv("NM_LOG_DIR", str(home / "logs"))
    monkeypatch.setenv("NM_DATA_DIR", str(home / "data"))
    monkeypatch.delenv("NM_GATEWAY_PORT", raising=False)
    monkeypatch.delenv("NM_CADDY_ADMIN_PORT")
    monkeypatch.setattr(cli, "tool", lambda name: f"/example/{name}")
    manifests = [
        Manifest(name, route, port, Path("services") / name)
        for name, route, port in [
            ("artifacts", "/artifacts", 8101),
            ("hello", "/hello", 8102),
            ("dashboard", "/", 8100),
            *([("agent", "/agent", 8103)] if selected == "agent" else []),
        ]
    ]
    monkeypatch.setattr(cli, "discover", lambda _: manifests)
    by_port = {service.port: service.name for service in manifests}
    commands, activated, probes, reloads = [], [], [], []
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(cli, "time", Mock(monotonic=lambda: now, sleep=sleep))

    class Jobs:
        def __init__(self, agents):
            self.agents = agents

        def inspect(self, name):
            return self.agents / f"{name}.plist", None

        def up(self, name, path, state, content, **kwargs):
            activated.append(name)
            if name == "caddy":
                reloads.append(kwargs["reload"])

    def execute(args, **kwargs):
        if args[0] == "/example/uv":
            command = "sync"
            if "--locked" not in args:
                lock.write_text("rewritten")
        else:
            command = "build" if "build" in args else "install"
            if command == "build":
                staged = Path(args[args.index("--outDir") + 1])
                staged.mkdir()
                (staged / "index.html").write_text("new")
        commands.append(command)
        if command == failure:
            raise CalledProcessError(1, args)

    def connect(host, port, *, timeout):
        name = by_port[port]
        assert activated == expected, "probe only after all selected jobs activate"
        assert host == "127.0.0.1" and 0 < timeout <= 1
        assert len(probes) < 100, "health checks must not busy-loop"
        connection = Mock()
        connection.getresponse.return_value.status = (
            503 if name == "artifacts" and (failure == "health" or now == 0) else 200
        )
        probes.append((name, connection))
        return connection

    monkeypatch.setattr(cli, "Jobs", Jobs)
    monkeypatch.setattr(cli.subprocess, "run", execute)
    monkeypatch.setattr(cli, "HTTPConnection", connect)
    monkeypatch.setattr(sys, "argv", ["nm", "up", *([selected] if selected else [])])

    def fail_agent(*_):
        raise ValueError(
            "agent provisioning helper (settings) exited with status 1: ModuleNotFoundError"
        )

    monkeypatch.setattr(cli.agent_zeta, "activate", fail_agent)
    result = cli.main()

    if failure == "agent-provision":
        assert (
            "could not activate pinned zeta: agent provisioning helper (settings) exited with status 1: ModuleNotFoundError"
            in capsys.readouterr().err
        )
    assert result == int(failure is not None), "only a healthy deploy can succeed"
    if failure in ("sync", "build"):
        assert dist.read_text() == "old", "preparation failure must preserve web/dist"
    else:
        assert dist.read_text() == "new"
    assert lock.read_text() == "locked", "up must sync without rewriting uv.lock"
    assert commands == (["sync"] if failure == "sync" else ["sync", "install", "build"])
    assert activated == expected
    for reload in reloads:
        assert reload and reload[-2:] == ["--address", "127.0.0.1:2019"], (
            "deploy must reload live"
        )
    assert {name for name, _ in probes} == set(expected) - {"caddy"}
    for name, connection in probes:
        route = "" if name == "dashboard" else f"/{name}"
        connection.request.assert_called_once_with("GET", f"{route}/healthz")
    if failure == "health":
        assert capsys.readouterr().err.strip().endswith("/healthz: artifacts")
        assert 0 < now <= 30
    elif "artifacts" in expected:
        assert [name for name, _ in probes].count("artifacts") == 2


def test_web_swap_preserves_old_dist_on_interrupt(monkeypatch, tmp_path):
    repo = tmp_path.resolve()
    dist = repo / "web" / "dist"
    dist.mkdir(parents=True)
    index = dist / "index.html"
    index.write_text("old")
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(cli, "tool", lambda name: name)
    rename = Path.rename

    def execute(args, **kwargs):
        if "--outDir" in args:
            staged = Path(args[-1])
            staged.mkdir()
            (staged / "index.html").write_text("new")

            def interrupt_swap(path, target):
                if path == staged and target == dist:
                    raise KeyboardInterrupt
                return rename(path, target)

            monkeypatch.setattr(Path, "rename", interrupt_swap)

    monkeypatch.setattr(cli.subprocess, "run", execute)
    with pytest.raises(KeyboardInterrupt):
        cli._build_web()

    assert index.is_file() and index.read_text() == "old", (
        "an interrupted swap must preserve the previous web build"
    )


@pytest.mark.parametrize(
    "local_file",
    [None, "public/local/data.txt", ".ENV", ".ENV.local"],
    ids=["cache", "ignored-public", "untracked-dotenv", "ignored-dotenv"],
)
def test_build_web_stamp_skip_and_invalidation(
    monkeypatch, tmp_path, capsys, local_file
):
    repo = tmp_path.resolve()
    web = repo / "web"
    web.mkdir()
    (repo / ".gitignore").write_text(
        "/web/dist/\n/web/node_modules/\n/web/.ENV.local\n/web/public/local/\n"
    )
    public_asset = web / "public/local/data.txt"
    (web / "node_modules").mkdir()
    (web / "node_modules/dependency").touch()
    src = web / "index.html"
    src.write_text("v1")

    real_run = subprocess.run

    def git(*args):
        return real_run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    git("init", "-q")
    git("add", ".gitignore", "web/index.html")
    git("commit", "-q", "-m", "init")

    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(cli, "tool", lambda name: f"/fake/{name}")
    version = "1.2.3"
    commands = []
    failure = None

    def execute(args, **kwargs):
        if args[0] != "/fake/bun":
            return real_run(args, **kwargs)
        if args[1] == "--version":
            return CompletedProcess(args, 0, f"{version}\n")
        command = "build" if "--outDir" in args else "install"
        commands.append(command)
        if failure == command:
            raise CalledProcessError(1, args)
        if command == "build":
            staged = Path(args[-1])
            staged.mkdir()
            (staged / "index.html").write_text(src.read_text())
            (staged / "assets").mkdir()
            (staged / "assets/chunk.js").write_text("export {};")
            if public_asset.exists():
                shutil.copytree(web / "public", staged, dirs_exist_ok=True)
        return CompletedProcess(args, 0)

    monkeypatch.setattr(cli.subprocess, "run", execute)
    dist = web / "dist"
    index = dist / "index.html"
    stamp = dist / ".dist-stamp"

    def assert_rebuild(*, stamped=True):
        commands.clear()
        cli._build_web()
        assert commands == ["install", "build"]
        assert index.read_text() == src.read_text()
        if stamped:
            assert stamp.is_file()
        else:
            assert not stamp.exists()

    def assert_skip():
        commands.clear()
        cli._build_web()
        assert commands == []
        assert capsys.readouterr().out.strip() == "web build: unchanged, skipped"

    assert_rebuild()
    assert_skip()
    if local_file is not None:
        path = web / local_file
        path.parent.mkdir(parents=True, exist_ok=True)
        copied = dist / "local/data.txt"
        for content in ("first", "other"):
            path.write_text(content)
            assert_rebuild(stamped=False)
            if path == public_asset:
                assert copied.read_text() == content
        path.unlink()
        assert_rebuild()
        assert not copied.exists()
        assert_skip()
        return

    git("commit", "-q", "--allow-empty", "-m", "same web tree")
    assert_skip()

    # An older CLI replaces the entire dist with no stamp.
    shutil.rmtree(dist)
    dist.mkdir()
    index.write_text("rolled back")
    assert_rebuild()
    index.unlink()  # A matching stamp alone is not enough.
    assert_rebuild()
    chunk = dist / "assets/chunk.js"
    chunk.unlink()  # index.html and the matching stamp both survive.
    assert_rebuild()
    assert chunk.read_text() == "export {};"
    chunk.write_text("")
    assert_rebuild()
    assert chunk.read_text() == "export {};"
    real_access = os.access
    with monkeypatch.context() as permissions:
        permissions.setattr(
            os, "access", lambda path, mode: path != chunk and real_access(path, mode)
        )
        assert_rebuild()
    record = json.loads(stamp.read_text())
    assert re.fullmatch(r"[0-9a-f]{64}", record["key"])
    assert record["files"] == {"assets/chunk.js": 10, "index.html": 2}
    assert_skip()
    stamp.write_text(record["key"] + "\n")  # Old format lacks an inventory.
    assert_rebuild()
    shutil.rmtree(dist)
    assert_rebuild()

    src.write_text("v2")
    assert_rebuild(stamped=False)
    git("checkout", "--", "web/index.html")
    assert_rebuild()
    untracked = web / "extra.ts"
    untracked.touch()
    assert_rebuild(stamped=False)
    untracked.unlink()
    assert_rebuild()

    src.write_text("v2")
    git("add", "web/index.html")
    git("commit", "-q", "-m", "update web")
    assert_rebuild()
    assert_skip()

    for name in ("NODE_ENV", "MODE", "VITE_EXAMPLE"):
        monkeypatch.setenv(name, "synthetic-build-input")
        assert_rebuild()
    version = "1.2.4"
    assert_rebuild()
    assert_skip()

    for failed_phase in ("install", "build"):
        failure = failed_phase
        # Return to the original key after failure: even then it must rebuild.
        with monkeypatch.context() as env:
            env.setenv("VITE_EXAMPLE", "failed-build-input")
            with pytest.raises(CalledProcessError):
                cli._build_web()
        assert index.read_text() == "v2"
        assert not stamp.exists()
        failure = None
        assert_rebuild()


def test_web_gateway_hides_build_stamp(tmp_path):
    dist = tmp_path / "web" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("the app")
    (dist / ".dist-stamp").write_text("build fingerprint fixture")
    dashboard = Manifest("dashboard", "/", 8100, tmp_path)
    with scratch_gateway([dashboard], tmp_path) as gateway:
        for path, expected in (
            ("/", 200),
            ("/.dist-stamp", 404),
            ("/.DIST-STAMP", 404),
        ):
            conn = HTTPConnection("127.0.0.1", gateway.port, timeout=2)
            try:
                conn.request("GET", path)
                assert conn.getresponse().status == expected
            finally:
                conn.close()


def test_changed_job_waits_for_bootout_before_bootstrap(monkeypatch, tmp_path):
    loaded = CompletedProcess([], 0, "", "")
    gone = CompletedProcess([], 1, "", "Could not find service")
    launchctl = Mock(side_effect=[loaded, loaded, loaded, gone, loaded])
    monkeypatch.setattr(cli.Jobs, "call", launchctl)
    jobs = cli.Jobs(tmp_path)
    target = jobs.target("example")
    path = tmp_path / "example.plist"
    path.write_bytes(b"old")

    jobs.up("example", path, "running", b"new")

    assert [entry.args for entry in launchctl.call_args_list] == [
        ("print", jobs.domain),
        ("bootout", target),
        ("print", target),
        ("print", target),
        ("bootstrap", jobs.domain, str(path)),
    ], "bootstrap must wait until print reports the service is gone"

    launchctl.reset_mock(side_effect=True)
    launchctl.return_value = loaded
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 10]
    monkeypatch.setattr(cli, "time", clock)
    with pytest.raises(TimeoutError, match=r"dev\.neenmachine\.example"):
        jobs.up("example", path, "running", b"another update")
    assert [entry.args for entry in launchctl.call_args_list] == [
        ("bootout", target),
        ("print", target),
    ]
    assert path.read_bytes() == b"new"

    launchctl.reset_mock()
    launchctl.return_value = CompletedProcess(
        [], 64, "", "Unrecognized target specifier."
    )
    clock.monotonic.side_effect = [0, 0, 0, 10]
    with pytest.raises(
        ValueError,
        match=r"could not inspect dev\.neenmachine\.example: Unrecognized target specifier\.",
    ):
        jobs.up("example", path, "running", b"another update")
    assert [entry.args for entry in launchctl.call_args_list] == [
        ("bootout", target),
        ("print", target),
    ]
    assert path.read_bytes() == b"new"


SUBCOMMANDS = next(a.choices for a in cli.parser()._actions if a.dest == "command")


def test_read_only_commands_exist():
    assert cli.READ_ONLY < SUBCOMMANDS.keys()


# Every unclassified subcommand lands here: it must reach live state from deploy
# and be refused elsewhere, or be added to cli.READ_ONLY.
@pytest.mark.parametrize("command", sorted(SUBCOMMANDS.keys() - cli.READ_ONLY))
@pytest.mark.parametrize("checkout", ["fun/machine/.worktrees/deploy", "fun/machine"])
def test_only_the_deploy_checkout_changes_live_state(
    monkeypatch, tmp_path, capsys, command, checkout
):
    home = tmp_path.resolve()
    deploy = home / "fun/machine/.worktrees/deploy"
    repo = home / checkout
    repo.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setattr(cli, "load_env", Mock())
    monkeypatch.setattr(
        cli,
        "discover",
        lambda _: (
            [Manifest("artifacts", "/artifacts", 8102, repo)]
            if command == "expose"
            else []
        ),
    )
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://node.example.invalid:10000")
    monkeypatch.setattr(cli, "tool", lambda name: f"/example/{name}")
    monkeypatch.setenv("NM_HOME", str(repo))
    monkeypatch.setenv("NM_DATA_DIR", str(repo / "data"))
    live = []

    def jobs(agents):
        live.append("launchd")
        raise OSError("stop after reaching launchd")

    monkeypatch.setattr(cli, "Jobs", jobs)
    monkeypatch.setattr(cli, "create_backup", lambda _: live.append("backup"))

    def subprocess_run(argv, **kwargs):
        live.append(argv[0])
        return Mock(returncode=0)

    monkeypatch.setattr(cli.subprocess, "run", subprocess_run)
    monkeypatch.setattr(cli.agent_zeta, "login", lambda *_: live.append("login"))
    monkeypatch.setattr(
        cli.agent_zeta,
        "relay_enroll",
        lambda _repo, _data, machine, gateway: live.append(("relay", machine, gateway)),
    )
    monkeypatch.setattr(
        cli.agent_zeta, "mcp_secret", lambda _data, name, _value: live.append(name)
    )
    monkeypatch.setattr(
        cli.agent_zeta, "github_token", lambda _data, _value: live.append("github")
    )
    monkeypatch.setattr(
        cli.documents_key,
        "run_command",
        lambda action, _data: live.append(("documents-key", action)) or 0,
    )
    monkeypatch.setattr(
        cli.media_init,
        "run_command",
        lambda *, verify_only=False: live.append(("media-init", verify_only)) or 0,
    )
    extra = {
        "agent-login": ["codex"],
        "agent-relay-enroll": ["--machine", "neenmachine-agent"],
        "agent-mcp-secret": ["API_KEY"],
        "documents-key": ["init"],
    }.get(command, [])
    monkeypatch.setattr(sys, "argv", ["nm", command, *extra])
    monkeypatch.setattr(sys, "stdin", io.StringIO("value\n"))

    cli.main()

    if repo == deploy:
        assert live, f"nm {command} must run from the deploy checkout"
        if command == "agent-relay-enroll":
            # The relay is on the gateway (Serve 443), not the :10000 pages listener.
            gateway = "https://node.example.invalid"
            assert live == [("relay", "neenmachine-agent", gateway)]
    else:
        assert live == [], f"nm {command} changed live state from {repo}"
        assert str(deploy) in capsys.readouterr().err, "the error names the deploy path"


def test_tool_keeps_stable_symlink_path(tmp_path, monkeypatch):
    # A brew upgrade replaces the versioned Cellar target; the plist must name
    # the PATH symlink so launchd keeps finding the binary.
    cellar = tmp_path / "Cellar/caddy/1.0/bin/caddy"
    cellar.parent.mkdir(parents=True)
    cellar.write_text("#!/bin/sh\n")
    cellar.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "caddy").symlink_to(cellar)
    monkeypatch.setenv("PATH", str(bin_dir))

    job = plistlib.loads(
        cli.agent_plist("caddy", [cli.tool("caddy"), "run"], tmp_path, tmp_path, {})
    )

    assert job["ProgramArguments"][0] == str(bin_dir / "caddy"), (
        "the caddy plist must use the PATH symlink, not the versioned target"
    )


def test_down_waits_for_unload_and_tolerates_stopped_jobs(monkeypatch, tmp_path):
    agents = tmp_path / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    path = agents / f"{cli.label('hello')}.plist"
    job = {"Label": cli.label("hello"), "WorkingDirectory": str(cli.REPO)}
    path.write_bytes(plistlib.dumps(job))
    # bootout is asynchronous: launchd still lists the job for one print after it.
    prints_after_bootout = None

    def launchctl(*args, **kwargs):
        nonlocal prints_after_bootout
        if args[0] == "bootout":
            prints_after_bootout = 1
            return CompletedProcess(args, 0, "", "")
        if args[0] == "print" and "/" in args[1].removeprefix("gui/"):
            if prints_after_bootout is None or prints_after_bootout > 0:
                if prints_after_bootout is not None:
                    prints_after_bootout -= 1
                return CompletedProcess(args, 0, f"\n\tpath = {path}\n", "")
            return CompletedProcess(args, 113, "", "Could not find service")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(cli.Jobs, "call", staticmethod(launchctl))
    manifests = {"hello": Mock()}

    cli._down("hello", manifests, tmp_path)
    assert not path.exists()
    # A second down right after the first must see the job gone, not an unowned job.
    cli._down("hello", manifests, tmp_path)
    assert prints_after_bootout == 0, "down must wait until launchd unloads the job"

    # A job that exits between inspect and bootout is already stopped, not an error.
    path.write_bytes(plistlib.dumps(job))
    prints_after_bootout = None
    exited = CompletedProcess([], 3, "", "Boot-out failed: 3: No such process")
    real = launchctl

    def exits_first(*args, **kwargs):
        nonlocal prints_after_bootout
        if args[0] == "bootout":
            prints_after_bootout = 0
            return exited
        return real(*args, **kwargs)

    monkeypatch.setattr(cli.Jobs, "call", staticmethod(exits_first))
    cli._down("hello", manifests, tmp_path)
    assert not path.exists()


def test_doctor_json_prints_only_failing_check_names(monkeypatch, tmp_path, capsys):
    repo = tmp_path.resolve()
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(Path, "home", lambda: repo)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setattr(cli, "discover", lambda _: [])
    monkeypatch.setenv("NM_HOME", str(repo))

    def doctor(*args):
        *_, failed = args
        print("backup: newest set /Volumes/ssd/nm-backup-x (40.0h old); stale")
        failed += ["backup", "Serve status"]
        return 1

    monkeypatch.setattr(cli, "doctor", doctor)
    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == 1
    out = capsys.readouterr().out
    assert json.loads(out) == {"failed": ["backup", "Serve status"]}
    assert "/Volumes" not in out


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


class _InProcessKeyCliProcess:
    """Runs `nm_svc_documents.key_cli.run_cli` over real OS pipes for fake-adapter tests."""

    def __init__(self, argv: list[str], *, adapter, use_stdin: bool) -> None:
        from nm_svc_documents.key_cli import run_cli

        self.returncode: int | None = None
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        if use_stdin:
            in_r, in_w = os.pipe()
            self.stdin = os.fdopen(in_w, "wb", buffering=0)
            child_in_fd: int | None = in_r
        else:
            self.stdin = None
            child_in_fd = None
        self.stdout = os.fdopen(out_r, "rb", buffering=0)
        self.stderr = os.fdopen(err_r, "rb", buffering=0)
        self._done = threading.Event()

        def _worker() -> None:
            try:
                in_stream = (
                    os.fdopen(child_in_fd, "r", encoding="utf-8")
                    if child_in_fd is not None
                    else io.StringIO("")
                )
                out_stream = os.fdopen(out_w, "w", encoding="utf-8")
                try:
                    with in_stream, out_stream:
                        self.returncode = run_cli(
                            argv,
                            key_adapter=adapter,
                            stdin=in_stream,
                            stdout=out_stream,
                        )
                finally:
                    os.close(err_w)
            finally:
                if self.returncode is None:
                    self.returncode = 1
                self._done.set()

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(["nm_svc_documents.key_cli"], timeout or 0)
        assert self.returncode is not None
        return self.returncode

    def kill(self) -> None:
        if self.stdin is not None:
            try:
                self.stdin.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        self._done.wait(timeout=2)


def _patch_documents_key_helper(monkeypatch, adapter):
    seen_argv: list[list[str]] = []

    def fake_popen(args, **kwargs):
        assert args[:4] == [
            sys.executable,
            "-I",
            "-m",
            "nm_svc_documents.key_cli",
        ]
        assert len(args) == 6
        seen_argv.append(list(args))
        return _InProcessKeyCliProcess(
            args[4:],
            adapter=adapter,
            use_stdin=kwargs.get("stdin") is subprocess.PIPE,
        )

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", fake_popen)
    return seen_argv


def _setup_documents_key_cli(monkeypatch, tmp_path, *, deploy: bool):
    home = tmp_path.resolve()
    deploy_dir = home / "fun/machine/.worktrees/deploy"
    repo = deploy_dir if deploy else home / "fun/machine"
    repo.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setattr(cli, "load_env", Mock())
    monkeypatch.setenv("NM_HOME", str(repo))
    monkeypatch.setenv("NM_DATA_DIR", str(repo / "data"))
    return deploy_dir, repo / "data"


@pytest.mark.parametrize("action", ["init", "restore", "acknowledge-recovery"])
def test_documents_key_mutations_are_deploy_only_and_status_is_read_only(
    monkeypatch, tmp_path, capsys, action
):
    from nm_svc_documents import InMemoryKeyAdapter

    deploy_dir, _data = _setup_documents_key_cli(monkeypatch, tmp_path, deploy=False)
    adapter = InMemoryKeyAdapter()
    _patch_documents_key_helper(monkeypatch, adapter)

    # Status works read-only outside deploy and discloses metadata only.
    monkeypatch.setattr(sys, "argv", ["nm", "documents-key", "status"])
    assert cli.main() == 0
    status_out = capsys.readouterr().out
    assert "documents-key state: key absent" in status_out
    assert "documents-key readiness: setup_required" in status_out

    # Mutations are refused outside deploy naming the deploy checkout path.
    monkeypatch.setattr(sys, "argv", ["nm", "documents-key", action])
    assert cli.main() == 1
    err = capsys.readouterr().err
    assert str(deploy_dir) in err
    assert adapter.check_presence() == "key_missing"


def test_documents_key_init_requires_tty_prints_once_and_ack_explicitly_states_confirmation(
    monkeypatch, tmp_path, capsys, caplog
):
    from nm_svc_documents import (
        DocumentStore,
        InMemoryKeyAdapter,
        parse_recovery_key,
    )

    caplog.set_level("DEBUG")
    _deploy, data_root = _setup_documents_key_cli(monkeypatch, tmp_path, deploy=True)
    adapter = InMemoryKeyAdapter()
    _patch_documents_key_helper(monkeypatch, adapter)

    # Non-TTY stdout is refused before generating or writing a key.
    monkeypatch.setattr(sys, "argv", ["nm", "documents-key", "init"])
    assert cli.main() == 1
    assert "terminal_required" in capsys.readouterr().err
    assert adapter.check_presence() == "key_missing"

    # Interactive TTY prints the one-time recovery key once to stdout only.
    tty_out = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_out)
    assert cli.main() == 0
    init_text = tty_out.getvalue()
    assert capsys.readouterr().err == ""
    recovery_lines = [
        line.strip()
        for line in init_text.splitlines()
        if line.strip().startswith("nm-doc-key-v1:")
    ]
    assert len(recovery_lines) == 1
    recovery_value = recovery_lines[0]
    raw_key = parse_recovery_key(recovery_value)
    assert adapter.load_master_key().master_key == raw_key

    # Duplicate init fails closed and never prints or overwrites the key.
    tty_out_dup = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_out_dup)
    assert cli.main() == 1
    dup_err = capsys.readouterr().err
    assert "key_already_exists" in dup_err
    assert tty_out_dup.getvalue() == ""
    assert recovery_value not in dup_err
    assert raw_key.hex() not in dup_err
    assert adapter.load_master_key().master_key == raw_key

    # Status after init and before ack shows recovery not acknowledged and never prints key.
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    status_buf = sys.stdout
    monkeypatch.setattr(sys, "argv", ["nm", "documents-key", "status"])
    assert cli.main() == 0
    status_text = status_buf.getvalue()
    assert "recovery not acknowledged" in status_text
    assert recovery_value not in status_text
    assert raw_key.hex() not in status_text

    # --help and output of acknowledge-recovery explicitly state it records operator confirmation.
    help_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", help_buf)
    monkeypatch.setattr(
        sys, "argv", ["nm", "documents-key", "acknowledge-recovery", "--help"]
    )
    with pytest.raises(SystemExit) as help_exit:
        cli.main()
    assert help_exit.value.code == 0
    assert "operator confirmation" in help_buf.getvalue().lower()
    assert "not proof" in help_buf.getvalue().lower()

    ack_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", ack_buf)
    monkeypatch.setattr(sys, "argv", ["nm", "documents-key", "acknowledge-recovery"])
    assert cli.main() == 0
    ack_text = ack_buf.getvalue()
    assert "operator confirmation" in ack_text.lower()
    assert "not proof" in ack_text.lower()
    assert recovery_value not in ack_text
    assert raw_key.hex() not in ack_text

    # Store is now ready and logs contain zero key material.
    store = DocumentStore(
        key_adapter=adapter, db_path=data_root / "documents" / "documents.db"
    )
    store.initialize()
    assert store.readiness() == "ready"
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert recovery_value not in logs
    assert raw_key.hex() not in logs


def test_documents_key_restore_hidden_prompt_stdin_and_no_argv_or_log_leak(
    monkeypatch, tmp_path, capsys, caplog
):
    from nm_svc_documents import (
        InMemoryKeyAdapter,
        encode_recovery_key,
        generate_master_key,
    )

    caplog.set_level("DEBUG")
    _setup_documents_key_cli(monkeypatch, tmp_path, deploy=True)
    adapter = InMemoryKeyAdapter()
    _patch_documents_key_helper(monkeypatch, adapter)

    raw_key = generate_master_key()
    recovery = encode_recovery_key(raw_key)

    # 1. Passing recovery key on argv (positional or flag) exits 2 with ZERO canary echo.
    for argv in (
        ["nm", "documents-key", "restore", recovery],
        ["nm", "documents-key", "restore", f"--key={recovery}"],
        ["nm", "documents-key", recovery],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            cli.main()
        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert recovery not in captured.out + captured.err
        assert raw_key.hex() not in captured.out + captured.err
        assert adapter.check_presence() == "key_missing"

    # 2. Invalid recovery key on stdin fails closed with ZERO canary leak.
    bad_canary = "nm-doc-key-v1:BADCANARYSECRET999"
    monkeypatch.setattr(sys, "argv", ["nm", "documents-key", "restore"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(bad_canary + "\n"))
    assert cli.main() == 1
    bad_captured = capsys.readouterr()
    assert "invalid_recovery_key" in bad_captured.err
    assert bad_canary not in bad_captured.out + bad_captured.err
    assert "BADCANARYSECRET999" not in bad_captured.out + bad_captured.err
    assert adapter.check_presence() == "key_missing"

    # 3. Single stdin line restores cleanly without printing or logging the key.
    monkeypatch.setattr(sys, "stdin", io.StringIO(recovery + "\n"))
    assert cli.main() == 0
    ok_captured = capsys.readouterr()
    assert "restored vault master key" in ok_captured.out
    assert recovery not in ok_captured.out + ok_captured.err
    assert raw_key.hex() not in ok_captured.out + ok_captured.err
    assert adapter.load_master_key().master_key == raw_key

    # 4. Duplicate restore via hidden TTY prompt refuses overwrite and preserves original key.
    other_key = generate_master_key()
    other_recovery = encode_recovery_key(other_key)
    prompts: list[str] = []

    def fake_getpass(prompt: str) -> str:
        prompts.append(prompt)
        return other_recovery

    monkeypatch.setattr(sys, "stdin", _FakeTTY())
    monkeypatch.setattr(cli.documents_key.getpass, "getpass", fake_getpass)
    assert cli.main() == 1
    dup_captured = capsys.readouterr()
    assert prompts == ["documents recovery key (hidden): "]
    assert "key_already_exists" in dup_captured.err
    assert other_recovery not in dup_captured.out + dup_captured.err
    assert other_key.hex() not in dup_captured.out + dup_captured.err
    assert adapter.load_master_key().master_key == raw_key

    # 5. Hidden TTY prompt succeeds on an empty adapter without printing or logging the key.
    adapter2 = InMemoryKeyAdapter()
    _patch_documents_key_helper(monkeypatch, adapter2)
    assert cli.main() == 0
    tty_captured = capsys.readouterr()
    assert other_recovery not in tty_captured.out + tty_captured.err
    assert other_key.hex() not in tty_captured.out + tty_captured.err
    assert adapter2.load_master_key().master_key == other_key

    logs = "\n".join(r.getMessage() for r in caplog.records)
    for forbidden in (
        recovery,
        raw_key.hex(),
        other_recovery,
        other_key.hex(),
        "BADCANARYSECRET999",
    ):
        assert forbidden not in logs


class _FailingTTY(_FakeTTY):
    def __init__(self, *, fail_on: str) -> None:
        super().__init__()
        self._fail_on = fail_on
        self.observed_text: list[str] = []

    def write(self, s: str) -> int:
        self.observed_text.append(s)
        if self._fail_on == "write":
            raise BrokenPipeError(f"broken pipe during write: {s}")
        return super().write(s)

    def flush(self) -> None:
        if self._fail_on == "flush":
            raise BrokenPipeError(f"broken pipe during flush: {self.getvalue()}")
        super().flush()


def _extract_recovery_lines(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith("nm-doc-key-v1:")
    ]


@pytest.mark.parametrize("fail_on", ["write", "flush"])
def test_documents_key_init_output_failure_retains_no_key_and_allows_retry(
    monkeypatch, tmp_path, capsys, caplog, fail_on
):
    from nm_svc_documents import (
        InMemoryKeyAdapter,
        inspect_vault,
        parse_recovery_key,
    )

    caplog.set_level("DEBUG")
    _deploy, data_root = _setup_documents_key_cli(monkeypatch, tmp_path, deploy=True)
    db_path = data_root / "documents" / "documents.db"
    adapter = InMemoryKeyAdapter()
    _patch_documents_key_helper(monkeypatch, adapter)
    monkeypatch.setattr(sys, "argv", ["nm", "documents-key", "init"])

    failing_tty = _FailingTTY(fail_on=fail_on)
    monkeypatch.setattr(sys, "stdout", failing_tty)
    rc = cli.main()
    err = capsys.readouterr().err

    assert adapter.check_presence() == "key_missing"
    assert adapter.load_master_key().status == "key_missing"
    assert rc == 1
    assert not db_path.exists()
    assert "recovery_output_failed" in err
    assert "broken pipe" not in err.lower()

    observed_tokens = _extract_recovery_lines("".join(failing_tty.observed_text))
    assert len(observed_tokens) == 1
    failed_recovery = observed_tokens[0]
    failed_raw_hex = parse_recovery_key(failed_recovery).hex()
    assert failed_recovery not in err
    assert failed_raw_hex not in err

    # Retrying init on a working TTY succeeds with a fresh recovery key and leaves DB uncreated.
    retry_tty = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", retry_tty)
    assert cli.main() == 0
    assert capsys.readouterr().err == ""
    retry_tokens = _extract_recovery_lines(retry_tty.getvalue())
    assert len(retry_tokens) == 1
    retry_recovery = retry_tokens[0]
    assert retry_recovery != failed_recovery
    retry_raw = parse_recovery_key(retry_recovery)
    assert adapter.load_master_key().master_key == retry_raw
    assert not db_path.exists()
    diag = inspect_vault(key_adapter=adapter, db_path=db_path)
    assert diag.state == "recovery_not_acknowledged"
    assert diag.readiness == "setup_required"

    logs = "\n".join(r.getMessage() for r in caplog.records)
    for forbidden in (
        failed_recovery,
        failed_raw_hex,
        retry_recovery,
        retry_raw.hex(),
    ):
        assert forbidden not in logs


def test_documents_key_init_delivers_and_flushes_before_store_and_handles_store_failure(
    monkeypatch, tmp_path, capsys, caplog
):
    from nm_core.errors import SafeError
    from nm_svc_documents import (
        InMemoryKeyAdapter,
        generate_master_key,
        parse_recovery_key,
    )

    caplog.set_level("DEBUG")
    _deploy, data_root = _setup_documents_key_cli(monkeypatch, tmp_path, deploy=True)
    db_path = data_root / "documents" / "documents.db"
    monkeypatch.setattr(sys, "argv", ["nm", "documents-key", "init"])

    # 1. Successful init delivers and flushes the one-time recovery key BEFORE storing.
    events: list[str] = []

    class _OrderingAdapter(InMemoryKeyAdapter):
        def store_master_key(self, master_key: bytes):
            events.append("store")
            return super().store_master_key(master_key)

    adapter = _OrderingAdapter()

    class _OrderingTTY(_FakeTTY):
        def write(self, s: str) -> int:
            if "nm-doc-key-v1:" in s:
                assert adapter.check_presence() == "key_missing"
                events.append("deliver_write")
            elif "stored new vault master key in Keychain" in s:
                events.append("confirm_write")
            return super().write(s)

        def flush(self) -> None:
            if events == ["deliver_write"]:
                assert adapter.check_presence() == "key_missing"
                events.append("deliver_flush")
            elif events == [
                "deliver_write",
                "deliver_flush",
                "store",
                "confirm_write",
            ]:
                events.append("confirm_flush")
            super().flush()

    _patch_documents_key_helper(monkeypatch, adapter)
    order_tty = _OrderingTTY()
    monkeypatch.setattr(sys, "stdout", order_tty)
    assert cli.main() == 0
    assert capsys.readouterr().err == ""
    assert events == [
        "deliver_write",
        "deliver_flush",
        "store",
        "confirm_write",
        "confirm_flush",
    ]
    order_text = order_tty.getvalue()
    order_tokens = _extract_recovery_lines(order_text)
    assert len(order_tokens) == 1
    assert order_text.count(order_tokens[0]) == 1
    assert "stored new vault master key in Keychain" in order_text
    assert "bin/nm documents-key acknowledge-recovery" in order_text
    assert adapter.load_master_key().master_key == parse_recovery_key(order_tokens[0])
    assert not db_path.exists()

    # 2. Final store failure (locked Keychain) leaves only an inert printed value and no DB.
    locked_adapter = InMemoryKeyAdapter(status="keychain_locked", present=False)
    _patch_documents_key_helper(monkeypatch, locked_adapter)
    locked_tty = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", locked_tty)
    assert cli.main() == 1
    locked_err = capsys.readouterr().err
    assert "keychain_locked" in locked_err
    locked_text = locked_tty.getvalue()
    locked_tokens = _extract_recovery_lines(locked_text)
    assert len(locked_tokens) == 1
    assert "stored new vault master key in Keychain" not in locked_text
    assert locked_adapter.check_presence() == "key_missing"
    assert locked_adapter.load_master_key().status == "keychain_locked"
    assert not db_path.exists()
    locked_hex = parse_recovery_key(locked_tokens[0]).hex()
    assert locked_tokens[0] not in locked_err
    assert locked_hex not in locked_err

    # 3. Concurrent duplicate race at final store preserves the winning key untouched.
    competing_key = generate_master_key()
    race_adapter = InMemoryKeyAdapter()

    class _RaceTTY(_FakeTTY):
        def flush(self) -> None:
            super().flush()
            race_adapter.set_key(competing_key)

    _patch_documents_key_helper(monkeypatch, race_adapter)
    race_tty = _RaceTTY()
    monkeypatch.setattr(sys, "stdout", race_tty)
    assert cli.main() == 1
    race_err = capsys.readouterr().err
    assert "key_already_exists" in race_err
    race_tokens = _extract_recovery_lines(race_tty.getvalue())
    assert len(race_tokens) == 1
    assert parse_recovery_key(race_tokens[0]) != competing_key
    assert race_adapter.load_master_key().master_key == competing_key
    assert not db_path.exists()
    race_hex = parse_recovery_key(race_tokens[0]).hex()
    assert race_tokens[0] not in race_err
    assert race_hex not in race_err

    # 4. Short write maps to fixed content-free SafeError with cleared cause/context.
    short_adapter = InMemoryKeyAdapter()

    class _ShortWriteTTY(_FakeTTY):
        def __init__(self) -> None:
            super().__init__()
            self.seen = ""

        def write(self, s: str) -> int:
            self.seen += s
            return max(0, len(s) - 1)

    short_tty = _ShortWriteTTY()
    _patch_documents_key_helper(monkeypatch, short_adapter)
    with pytest.raises(SafeError) as short_exc:
        cli.documents_key.run_command("init", data_root, stdout=short_tty)
    assert "recovery_output_failed" in str(short_exc.value)
    assert short_exc.value.__cause__ is None
    assert short_exc.value.__context__ is None
    short_tokens = _extract_recovery_lines(short_tty.seen)
    assert len(short_tokens) == 1
    assert short_tokens[0] not in str(short_exc.value)
    assert parse_recovery_key(short_tokens[0]).hex() not in str(short_exc.value)
    assert short_adapter.check_presence() == "key_missing"
    assert not db_path.exists()

    logs = "\n".join(r.getMessage() for r in caplog.records)
    for token in (*order_tokens, *locked_tokens, *race_tokens, *short_tokens):
        assert token not in logs
        assert parse_recovery_key(token).hex() not in logs
    assert competing_key.hex() not in logs


@pytest.mark.parametrize(
    ("action", "script", "expected_code"),
    [
        (
            "status",
            "import sys, time; sys.stderr.write('HELPER_CANARY_9911\\n'); sys.stderr.flush(); time.sleep(10)",
            "helper_timeout",
        ),
        (
            "status",
            "import sys; sys.stderr.write('HELPER_CANARY_9911\\n'); sys.stderr.flush(); sys.exit(1)",
            "helper_failed",
        ),
        (
            "status",
            "import os, signal, sys; sys.stderr.write('HELPER_CANARY_9911\\n'); sys.stderr.flush(); os.kill(os.getpid(), signal.SIGKILL)",
            "helper_failed",
        ),
        ("status", "print('not json')", "helper_failed"),
        (
            "status",
            'print(\'{"schema_version":1,"ok":true,"x":NaN}\')',
            "helper_failed",
        ),
        (
            "status",
            'print(\'{"schema_version":1,"schema_version":1,"ok":true,"action":"status","lines":[]}\')',
            "helper_failed",
        ),
        ("status", "print('x' * (20 * 1024))", "helper_failed"),
        (
            "status",
            (
                "import sys; sys.stderr.write('E' * (70 * 1024)); sys.stderr.flush(); "
                'print(\'{"schema_version":1,"ok":true,"action":"status","lines":'
                '["state: ready","readiness: ready","key: present","recovery: acknowledged","self-test: ok"]}\')'
            ),
            "helper_failed",
        ),
        (
            "status",
            'import sys; print(\'{"schema_version":1,"ok":false,"error_code":"HELPER_CANARY_9911"}\'); sys.exit(2)',
            "helper_failed",
        ),
        (
            "status",
            'print(\'{"schema_version":1,"ok":false,"error_code":"key_missing"}\')',
            "helper_failed",
        ),
        (
            "status",
            (
                'print(\'{"schema_version":1,"ok":true,"action":"status","lines":'
                '["state: HELPER_CANARY_9911","readiness: ready","key: present","recovery: acknowledged","self-test: ok"]}\')'
            ),
            "helper_failed",
        ),
        (
            "init",
            'print(\'{"schema_version":1,"ok":true,"action":"init"}\')',
            "helper_failed",
        ),
        (
            "init",
            'print(\'{"schema_version":1,"stage":"deliver_recovery","recovery_key":"nm-doc-key-v1:HELPER_CANARY_9911"}\')',
            "helper_failed",
        ),
    ],
    ids=[
        "timeout",
        "nonzero",
        "signal",
        "bad-json",
        "nan-json",
        "dup-key",
        "oversized-stdout",
        "oversized-stderr",
        "unknown-error-code",
        "error-on-exit-0",
        "bad-status-line",
        "init-skips-delivery",
        "init-bad-recovery-format",
    ],
)
def test_documents_key_helper_subprocess_failures_and_protocol_validation(
    monkeypatch, tmp_path, action, script, expected_code
):
    from nm_core.errors import SafeError

    real_popen = subprocess.Popen
    spawned: list[subprocess.Popen[bytes]] = []

    def fake_popen(args, **kwargs):
        assert args[:4] == [sys.executable, "-I", "-m", "nm_svc_documents.key_cli"]
        assert args[4] == action
        proc = real_popen([sys.executable, "-I", "-c", script], **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", fake_popen)
    out = _FakeTTY()
    with pytest.raises(SafeError) as exc_info:
        cli.documents_key.run_command(
            action, tmp_path / "data", stdout=out, timeout=0.3
        )
    msg = str(exc_info.value)
    assert f"documents-key: {expected_code}:" in msg
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert "HELPER_CANARY_9911" not in msg
    assert "HELPER_CANARY_9911" not in out.getvalue()
    assert len(spawned) == 1
    assert spawned[0].returncode is not None


def test_documents_key_restore_sends_secret_only_on_stdin_and_rejects_surrogates(
    monkeypatch, tmp_path, caplog
):
    from nm_core.errors import SafeError
    from nm_svc_documents import encode_recovery_key, generate_master_key

    caplog.set_level("DEBUG")
    raw_key = generate_master_key()
    recovery = encode_recovery_key(raw_key)
    record_file = tmp_path / "helper-observed.json"
    real_popen = subprocess.Popen
    spawned_args: list[list[str]] = []

    script = (
        "import json, os, sys; "
        "from pathlib import Path; "
        "secret = sys.stdin.read(); "
        "Path(sys.argv[1]).write_text(json.dumps({"
        "'argv': sys.argv[2:], "
        "'env_has_secret': any(secret.strip() in v for v in os.environ.values()), "
        "'stdin_exact': secret"
        "})); "
        'print(\'{"schema_version":1,"ok":true,"action":"restore","state":"ready"}\')'
    )

    def fake_popen(args, **kwargs):
        assert args[:4] == [sys.executable, "-I", "-m", "nm_svc_documents.key_cli"]
        assert len(args) == 6
        assert args[4] == "restore"
        assert recovery not in " ".join(args)
        assert raw_key.hex() not in " ".join(args)
        spawned_args.append(list(args))
        return real_popen(
            [sys.executable, "-I", "-c", script, str(record_file), *args[4:]],
            **kwargs,
        )

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", fake_popen)
    out = io.StringIO()
    assert (
        cli.documents_key.run_command(
            "restore",
            tmp_path / "data",
            stdin=io.StringIO(recovery + "\n"),
            stdout=out,
        )
        == 0
    )
    observed = json.loads(record_file.read_text(encoding="utf-8"))
    assert observed["argv"] == ["restore", str(tmp_path / "data")]
    assert observed["env_has_secret"] is False
    assert observed["stdin_exact"] == recovery + "\n"
    assert recovery not in out.getvalue()
    assert raw_key.hex() not in out.getvalue()
    assert len(spawned_args) == 1

    # Lone surrogate and oversized stdin fail closed before spawning any helper.
    for bad_input in (f"nm-doc-key-v1:CANARY\udc00{'0' * 57}\n", "a" * 300 + "\n"):
        with pytest.raises(SafeError) as bad_exc:
            cli.documents_key.run_command(
                "restore",
                tmp_path / "data",
                stdin=io.StringIO(bad_input),
                stdout=io.StringIO(),
            )
        assert "invalid_recovery_key" in str(bad_exc.value)
        assert bad_exc.value.__cause__ is None
        assert bad_exc.value.__context__ is None
        assert "CANARY" not in str(bad_exc.value)
    assert len(spawned_args) == 1
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert recovery not in logs
    assert raw_key.hex() not in logs


def test_documents_key_init_interrupted_output_aborts_real_subprocess_before_store(
    monkeypatch, tmp_path
):
    from nm_core.errors import SafeError
    from nm_svc_documents import encode_recovery_key, generate_master_key

    marker = tmp_path / "stored.marker"
    real_popen = subprocess.Popen
    spawned: list[subprocess.Popen[bytes]] = []
    candidate = encode_recovery_key(generate_master_key())

    script = """
import json, sys
from http.client import HTTPConnection
from pathlib import Path
marker = Path(sys.argv[1])
rec = sys.argv[2]
sys.stdout.write(json.dumps({"schema_version": 1, "stage": "deliver_recovery", "recovery_key": rec}) + "\\n")
sys.stdout.flush()
raw = sys.stdin.readline()
ack = json.loads(raw) if raw.strip() else {}
if ack == {"schema_version": 1, "delivered": True}:
    marker.write_text("stored")
    sys.stdout.write(json.dumps({"schema_version": 1, "ok": True, "action": "init"}) + "\\n")
    sys.stdout.flush()
    sys.exit(0)
sys.stdout.write(json.dumps({"schema_version": 1, "ok": False, "error_code": "recovery_output_failed"}) + "\\n")
sys.stdout.flush()
sys.exit(2)
"""

    def fake_popen(args, **kwargs):
        assert args[:4] == [sys.executable, "-I", "-m", "nm_svc_documents.key_cli"]
        assert args[4] == "init"
        proc = real_popen(
            [sys.executable, "-I", "-c", script, str(marker), candidate], **kwargs
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", fake_popen)

    for fail_on in ("write", "flush"):
        with pytest.raises(SafeError) as exc_info:
            cli.documents_key.run_command(
                "init", tmp_path / "data", stdout=_FailingTTY(fail_on=fail_on)
            )
        assert "recovery_output_failed" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert candidate not in str(exc_info.value)
        assert not marker.exists()
        assert spawned[-1].returncode is not None

    # Working TTY completes handshake and commits store in the child process.
    ok_tty = _FakeTTY()
    assert cli.documents_key.run_command("init", tmp_path / "data", stdout=ok_tty) == 0
    assert marker.exists()
    assert _extract_recovery_lines(ok_tty.getvalue()) == [candidate]


def test_documents_key_real_key_cli_subprocess_linux_fail_closed(monkeypatch, tmp_path):
    real_popen = subprocess.Popen

    def linux_key_cli_popen(args, **kwargs):
        assert args[:4] == [sys.executable, "-I", "-m", "nm_svc_documents.key_cli"]
        wrapper = (
            "import ctypes, sys, sysconfig; "
            "sysconfig.get_config_vars(); "
            "sys.platform = 'linux'; "
            "ctypes.CDLL = lambda *a, **k: (_ for _ in ()).throw(AssertionError('CDLL forbidden')); "
            "from nm_svc_documents.key_cli import run_cli; "
            "raise SystemExit(run_cli(sys.argv[1:]))"
        )
        return real_popen([sys.executable, "-I", "-c", wrapper, *args[4:]], **kwargs)

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", linux_key_cli_popen)
    status_out = io.StringIO()
    assert (
        cli.documents_key.run_command("status", tmp_path / "data", stdout=status_out)
        == 0
    )
    assert "documents-key state: keychain unavailable" in status_out.getvalue()
    assert "documents-key readiness: key_unavailable" in status_out.getvalue()
    assert cli.documents_key.doctor_checks(tmp_path / "data") == (
        ("documents key", False, "", "keychain unavailable"),
        ("documents recovery", False, "", "recovery not acknowledged"),
        ("documents self-test", False, "", "keychain unavailable"),
        ("documents vault", False, "", "keychain unavailable"),
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_gone(pid: int, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.01)
    return not _pid_alive(pid)


def _force_kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class _InterruptingTTY(_FakeTTY):
    def write(self, s: str) -> int:
        raise KeyboardInterrupt("operator interrupted terminal output")


def _descendant_spawn_prefix(*, inherit_pipes: bool) -> str:
    pipe_args = (
        ""
        if inherit_pipes
        else ", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
    )
    return (
        "import json, os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "pid_file = Path(sys.argv[1])\n"
        "desc = subprocess.Popen("
        f"[sys.executable, '-I', '-c', 'import time; time.sleep(30)']{pipe_args})\n"
        "tmp = pid_file.with_suffix('.tmp')\n"
        "tmp.write_text(str(desc.pid), encoding='utf-8')\n"
        "os.replace(tmp, pid_file)\n"
    )


@pytest.mark.parametrize(
    ("mode", "action", "inherit_pipes", "timeout", "expected_code"),
    [
        ("simple-timeout-held-pipes", "status", True, 0.5, "helper_timeout"),
        (
            "simple-direct-exit-before-timeout-held-pipes",
            "status",
            True,
            0.5,
            "helper_timeout",
        ),
        ("simple-nonzero-direct-exit-detached", "status", False, 2.0, "helper_failed"),
        (
            "simple-protocol-failure-direct-exit-detached",
            "status",
            False,
            2.0,
            "helper_failed",
        ),
        ("simple-stdout-overflow-detached", "status", False, 2.0, "helper_failed"),
        ("init-timeout-held-pipes", "init", True, 0.5, "helper_timeout"),
        (
            "init-abort-output-failure-direct-exit-detached",
            "init",
            False,
            2.0,
            "recovery_output_failed",
        ),
        (
            "init-protocol-failure-stage2-direct-exit-detached",
            "init",
            False,
            2.0,
            "helper_failed",
        ),
        ("init-interrupted-during-tty-output", "init", True, 2.0, None),
        ("doctor-timeout-held-pipes", "doctor", True, 0.5, "doctor_fail_closed"),
    ],
    ids=[
        "simple-timeout-held-pipes",
        "simple-direct-exit-before-timeout-held-pipes",
        "simple-nonzero-direct-exit-detached",
        "simple-protocol-failure-direct-exit-detached",
        "simple-stdout-overflow-detached",
        "init-timeout-held-pipes",
        "init-abort-output-failure-direct-exit-detached",
        "init-protocol-failure-stage2-direct-exit-detached",
        "init-interrupted-during-tty-output",
        "doctor-timeout-held-pipes",
    ],
)
def test_documents_key_helper_kills_descendant_process_group_on_unsuccessful_exit(
    monkeypatch, tmp_path, mode, action, inherit_pipes, timeout, expected_code
):
    from nm_core.errors import SafeError
    from nm_svc_documents import encode_recovery_key, generate_master_key

    real_popen = subprocess.Popen
    pid_file = tmp_path / f"{mode}.descendant.pid"
    candidate = encode_recovery_key(generate_master_key())
    prefix = _descendant_spawn_prefix(inherit_pipes=inherit_pipes)

    bodies = {
        "simple-timeout-held-pipes": (
            "sys.stderr.write('DESCENDANT_CANARY_7731\\n'); sys.stderr.flush(); "
            "time.sleep(30)\n"
        ),
        "simple-direct-exit-before-timeout-held-pipes": (
            'print(\'{"schema_version":1,"ok":true,"action":"status","lines":'
            '["state: ready","readiness: ready","key: present","recovery: acknowledged","self-test: ok"]}\', flush=True)\n'
            "sys.exit(0)\n"
        ),
        "simple-nonzero-direct-exit-detached": (
            "sys.stderr.write('DESCENDANT_CANARY_7731\\n'); sys.stderr.flush(); "
            "sys.exit(1)\n"
        ),
        "simple-protocol-failure-direct-exit-detached": (
            'print(\'{"schema_version":1,"ok":true,"action":"status","lines":'
            '["state: DESCENDANT_CANARY_7731","readiness: ready","key: present","recovery: acknowledged","self-test: ok"]}\', flush=True)\n'
            "sys.exit(0)\n"
        ),
        "simple-stdout-overflow-detached": (
            "sys.stdout.write('X' * (20 * 1024)); sys.stdout.flush(); sys.exit(0)\n"
        ),
        "init-timeout-held-pipes": (
            "sys.stderr.write('DESCENDANT_CANARY_7731\\n'); sys.stderr.flush(); "
            "time.sleep(30)\n"
        ),
        "init-abort-output-failure-direct-exit-detached": (
            "rec = sys.argv[2]\n"
            'sys.stdout.write(json.dumps({"schema_version": 1, "stage": "deliver_recovery", "recovery_key": rec}) + "\\n")\n'
            "sys.stdout.flush()\n"
            "sys.stdin.readline()\n"
            'sys.stdout.write(json.dumps({"schema_version": 1, "ok": False, "error_code": "recovery_output_failed"}) + "\\n")\n'
            "sys.stdout.flush()\n"
            "sys.exit(2)\n"
        ),
        "init-protocol-failure-stage2-direct-exit-detached": (
            "rec = sys.argv[2]\n"
            'sys.stdout.write(json.dumps({"schema_version": 1, "stage": "deliver_recovery", "recovery_key": rec}) + "\\n")\n'
            "sys.stdout.flush()\n"
            "sys.stdin.readline()\n"
            "sys.stdout.write('DESCENDANT_CANARY_7731 not json\\n')\n"
            "sys.stdout.flush()\n"
            "sys.exit(0)\n"
        ),
        "init-interrupted-during-tty-output": (
            "rec = sys.argv[2]\n"
            'sys.stdout.write(json.dumps({"schema_version": 1, "stage": "deliver_recovery", "recovery_key": rec}) + "\\n")\n'
            "sys.stdout.flush()\n"
            "sys.stdin.readline()\n"
            "time.sleep(30)\n"
        ),
        "doctor-timeout-held-pipes": (
            "sys.stderr.write('DESCENDANT_CANARY_7731\\n'); sys.stderr.flush(); "
            "time.sleep(30)\n"
        ),
    }
    script = prefix + bodies[mode]
    spawned: list[subprocess.Popen[bytes]] = []

    def fake_popen(args, **kwargs):
        assert args[:4] == [sys.executable, "-I", "-m", "nm_svc_documents.key_cli"]
        assert args[4] == action
        proc = real_popen(
            [sys.executable, "-I", "-c", script, str(pid_file), candidate], **kwargs
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", fake_popen)

    # Unrelated live process in caller's own process group; must survive cleanup.
    sibling = real_popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    descendant_pid: int | None = None
    try:
        if mode == "doctor-timeout-held-pipes":
            checks = cli.documents_key.doctor_checks(tmp_path / "data", timeout=timeout)
            assert checks == (
                ("documents key", False, "", "keychain unavailable"),
                ("documents recovery", False, "", "recovery not acknowledged"),
                ("documents self-test", False, "", "keychain unavailable"),
                ("documents vault", False, "", "keychain unavailable"),
            )
        elif mode == "init-interrupted-during-tty-output":
            with pytest.raises(KeyboardInterrupt):
                cli.documents_key.run_command(
                    "init",
                    tmp_path / "data",
                    stdout=_InterruptingTTY(),
                    timeout=timeout,
                )
        else:
            out = (
                _FailingTTY(fail_on="flush")
                if mode == "init-abort-output-failure-direct-exit-detached"
                else _FakeTTY()
            )
            with pytest.raises(SafeError) as exc_info:
                cli.documents_key.run_command(
                    action, tmp_path / "data", stdout=out, timeout=timeout
                )
            msg = str(exc_info.value)
            assert f"documents-key: {expected_code}:" in msg
            assert exc_info.value.__cause__ is None
            assert exc_info.value.__context__ is None
            assert "DESCENDANT_CANARY_7731" not in msg
            assert candidate not in msg

        assert len(spawned) == 1
        assert spawned[0].returncode is not None
        assert pid_file.exists(), (
            f"helper failed to record sentinel descendant for {mode}"
        )
        descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _wait_pid_gone(descendant_pid, timeout=2.0), (
            f"sentinel descendant pid={descendant_pid} survived after {mode}"
        )
        assert _pid_alive(sibling.pid), "unrelated sibling process was killed"
    finally:
        if descendant_pid is not None:
            _force_kill_pid(descendant_pid)
        if sibling.poll() is None:
            sibling.kill()
        sibling.wait(timeout=2)


def test_documents_key_helper_successful_paths_do_not_kill_unrelated_processes(
    monkeypatch, tmp_path
):
    from nm_svc_documents import encode_recovery_key, generate_master_key

    real_popen = subprocess.Popen
    real_killpg = os.killpg
    candidate = encode_recovery_key(generate_master_key())
    killpg_calls: list[tuple[int, int]] = []
    recorded_meta: list[Path] = []
    spawned: list[subprocess.Popen[bytes]] = []

    def spy_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(cli.documents_key.os, "killpg", spy_killpg)

    def fake_popen(args, **kwargs):
        assert args[:4] == [sys.executable, "-I", "-m", "nm_svc_documents.key_cli"]
        action = args[4]
        meta_file = tmp_path / f"{action}-{len(recorded_meta)}.meta.json"
        recorded_meta.append(meta_file)
        header = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path(sys.argv[1]).write_text(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp()}), encoding='utf-8')\n"
        )
        if action == "status":
            body = (
                'print(\'{"schema_version":1,"ok":true,"action":"status","lines":'
                '["state: ready","readiness: ready","key: present","recovery: acknowledged","self-test: ok"]}\', flush=True)\n'
            )
        elif action == "doctor":
            body = (
                'print(\'{"schema_version":1,"ok":true,"action":"doctor","checks":['
                '{"subject":"documents key","good":true,"success":"present","failure":""},'
                '{"subject":"documents recovery","good":true,"success":"acknowledged","failure":""},'
                '{"subject":"documents self-test","good":true,"success":"ok","failure":""},'
                '{"subject":"documents vault","good":true,"success":"ready","failure":""}]}\', flush=True)\n'
            )
        else:
            assert action == "init"
            body = (
                "rec = sys.argv[2]\n"
                'print(json.dumps({"schema_version": 1, "stage": "deliver_recovery", "recovery_key": rec}), flush=True)\n'
                "ack = json.loads(sys.stdin.readline())\n"
                'assert ack == {"schema_version": 1, "delivered": True}\n'
                'print(\'{"schema_version":1,"ok":true,"action":"init"}\', flush=True)\n'
            )
        proc = real_popen(
            [sys.executable, "-I", "-c", header + body, str(meta_file), candidate],
            **kwargs,
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", fake_popen)

    sibling = real_popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        status_out = io.StringIO()
        assert (
            cli.documents_key.run_command(
                "status", tmp_path / "data", stdout=status_out
            )
            == 0
        )
        assert "documents-key state: ready" in status_out.getvalue()

        assert cli.documents_key.doctor_checks(tmp_path / "data") == (
            ("documents key", True, "present", ""),
            ("documents recovery", True, "acknowledged", ""),
            ("documents self-test", True, "ok", ""),
            ("documents vault", True, "ready", ""),
        )

        init_out = _FakeTTY()
        assert (
            cli.documents_key.run_command("init", tmp_path / "data", stdout=init_out)
            == 0
        )
        assert _extract_recovery_lines(init_out.getvalue()) == [candidate]

        assert killpg_calls == []
        assert len(spawned) == 3
        assert all(proc.returncode == 0 for proc in spawned)
        caller_pgrp = os.getpgrp()
        for meta_file in recorded_meta:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            assert meta["pgid"] == meta["pid"]
            assert meta["pgid"] != caller_pgrp
        assert _pid_alive(sibling.pid)
    finally:
        if sibling.poll() is None:
            sibling.kill()
        sibling.wait(timeout=2)
