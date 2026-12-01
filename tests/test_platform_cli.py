import re
import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock, call

import pytest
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

    monkeypatch.setenv("NM_GATEWAY_PORT", "2019")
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
