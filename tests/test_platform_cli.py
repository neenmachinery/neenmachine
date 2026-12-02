import re
import sys
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from unittest.mock import Mock, call

import pytest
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
    assert {"doctor", "expose", "unexpose"} <= commands
    for command in sorted(commands):
        monkeypatch.setattr(sys, "argv", ["nm", command, "--help"])
        with pytest.raises(SystemExit) as result:
            cli.main()
        assert result.value.code == 0, (
            f"AGENTS.md names unknown command: bin/nm {command}"
        )


def test_expose_and_unexpose_use_only_tailscale_serve(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli, "REPO", tmp_path)
    monkeypatch.setattr(cli, "DEPLOY", Path())
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.delenv("NM_TAILSCALE", raising=False)
    monkeypatch.delenv("NM_GATEWAY_PORT", raising=False)
    execute = Mock()
    monkeypatch.setattr(cli.subprocess, "run", execute)

    monkeypatch.setattr(sys, "argv", ["nm", "expose"])
    assert cli.main() == 0
    monkeypatch.setenv("NM_TAILSCALE", "/example/Tailscale")
    monkeypatch.setenv("NM_GATEWAY_PORT", "8180")
    assert cli.main() == 0

    monkeypatch.setenv("NM_CADDY_ADMIN_PORT", "8191")
    monkeypatch.setenv("NM_GATEWAY_PORT", "8191")
    assert cli.main() == 1
    assert "Caddy admin port" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", ["nm", "unexpose"])
    assert cli.main() == 0
    assert execute.call_args_list == [
        call(
            [
                "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                "serve",
                "--bg",
                "--https=443",
                "http://127.0.0.1:8080",
            ],
            check=True,
        ),
        call(
            [
                "/example/Tailscale",
                "serve",
                "--bg",
                "--https=443",
                "http://127.0.0.1:8180",
            ],
            check=True,
        ),
        call(["/example/Tailscale", "serve", "reset"], check=True),
    ]


@pytest.mark.parametrize(
    ("selected", "failure", "expected"),
    [
        ("artifacts", None, ["dashboard", "artifacts", "caddy"]),
        (None, None, ["artifacts", "hello", "dashboard", "caddy"]),
        ("dashboard", None, ["dashboard", "caddy"]),
        ("artifacts", "health", ["dashboard", "artifacts", "caddy"]),
        ("artifacts", "sync", []),
        ("artifacts", "build", []),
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
    monkeypatch.setattr(cli, "DEPLOY", Path("repo"))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setattr(cli, "load_env", Mock())
    monkeypatch.setenv("NM_HOME", str(repo))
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

    result = cli.main()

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
    monkeypatch.setattr(cli, "discover", lambda _: [])
    monkeypatch.setattr(cli, "tool", lambda name: f"/example/{name}")
    monkeypatch.setenv("NM_HOME", str(repo))
    live = []

    def jobs(agents):
        live.append("launchd")
        raise OSError("stop after reaching launchd")

    monkeypatch.setattr(cli, "Jobs", jobs)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: live.append(a[0][0]))
    monkeypatch.setattr(sys, "argv", ["nm", command])

    cli.main()

    if repo == deploy:
        assert live, f"nm {command} must run from the deploy checkout"
    else:
        assert live == [], f"nm {command} changed live state from {repo}"
        assert str(deploy) in capsys.readouterr().err, "the error names the deploy path"
