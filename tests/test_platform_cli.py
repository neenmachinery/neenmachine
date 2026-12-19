import io
import json
import plistlib
import re
import sys
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from unittest.mock import Mock, call

import pytest
from nm_core import config
from nm_core.manifest import Manifest
from nm_platform import cli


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
    extra = {
        "agent-login": ["codex"],
        "agent-relay-enroll": ["--machine", "neenmachine-agent"],
        "agent-mcp-secret": ["API_KEY"],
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
