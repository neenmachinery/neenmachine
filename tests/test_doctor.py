import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from nm_platform import cli
from nm_platform.render import service_args


@pytest.mark.parametrize(
    ("mode", "github", "funnel", "bind", "host", "loaded", "message"),
    [
        (0o600, False, False, "127.0.0.1", "127.0.0.1", True, "Funnel off"),
        (0o600, True, False, "127.0.0.1", "127.0.0.1", True, "github: not logged in"),
        (0o644, False, False, "127.0.0.1", "127.0.0.1", True, "unsafe mode 0644"),
        (0o600, False, True, "127.0.0.1", "127.0.0.1", True, "Funnel enabled"),
        (
            0o600,
            False,
            False,
            "0.0.0.0",
            "127.0.0.1",
            True,
            "Caddy listeners: not loopback only",
        ),
        (
            0o600,
            False,
            False,
            "127.0.0.1",
            "0.0.0.0",
            True,
            "hello listener: unexpected launch arguments",
        ),
        (0o600, False, False, "127.0.0.1", "127.0.0.1", False, "hello job: not loaded"),
    ],
)
def test_doctor_reports_problems_without_values(
    mode, github, funnel, bind, host, loaded, message, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(cli, "REPO", tmp_path)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    for key in ("PRESENT_KEY", "OTHER_KEY", "NM_TAILSCALE", "NM_GITHUB_REPOS"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    env = tmp_path / ".env"
    env.write_text(
        "PRESENT_KEY=dummy-value-never-printed\nNM_TAILSCALE=/example/Tailscale\n"
        "OTHER_KEY=other-dummy-value\n"
        + ("NM_GITHUB_REPOS=example/dummy-repo\n" if github else "")
    )
    env.chmod(mode)
    service = tmp_path / "services/hello"
    service.mkdir(parents=True)
    (service / "service.toml").write_text(
        'name = "hello"\nroute = "/hello"\nport = 8101\nsecrets = ["PRESENT_KEY", "OTHER_KEY"]\n'
    )
    config = tmp_path / ".nm/Caddyfile"
    args = service_args(tmp_path, cli.discover(tmp_path)[0])
    args[5] = host
    for name, command_args in {
        "hello": args,
        "caddy": ["caddy", "run", "--config", str(config), "--adapter", "caddyfile"],
    }.items():
        (tmp_path / f"{name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": command_args})
        )

    def inspect(name):
        return (
            tmp_path / f"{name}.plist",
            "running" if loaded or name == "caddy" else None,
        )

    class Jobs:
        def __init__(self, _agents):
            self.inspect = inspect

    monkeypatch.setattr(cli, "Jobs", Jobs)
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if command[0] == "gh":
            return subprocess.CompletedProcess(
                command, 4, stdout=b"", stderr=b"dummy-stderr"
            )
        if command[0] == "caddy":
            data = {
                "admin": {"listen": "127.0.0.1:2019"},
                "apps": {
                    "http": {
                        "servers": {
                            "srv0": {
                                "listen": [f"{bind}:8080"],
                                "automatic_https": {"disable": True},
                            }
                        }
                    }
                },
            }
        else:
            data = {
                "Foreground": {
                    "session": {"AllowFunnel": {"host.example.invalid:443": funnel}}
                }
            }
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(data), stderr="dummy-stderr"
        )

    monkeypatch.setattr(cli.subprocess, "run", execute)
    monkeypatch.setattr(sys, "argv", ["nm", "doctor"])
    assert cli.main() == (0 if message == "Funnel off" else 1)
    output = capsys.readouterr()
    assert "PRESENT_KEY" not in os.environ
    assert message in output.out
    assert f"github: {'not logged in' if github else 'not configured'}" in output.out
    assert "hello secret PRESENT_KEY: present" in output.out
    assert "hello secret OTHER_KEY: present" in output.out
    assert "dummy-" not in output.out + output.err
    assert "host.example.invalid" not in output.out
    probe = [("gh", "api", "--method", "GET", "--include", "--", "user")]
    assert commands == (probe if github else []) + [
        ("caddy", "adapt", "--config", str(config), "--adapter", "caddyfile"),
        ("/example/Tailscale", "serve", "status", "--json"),
    ]


@pytest.mark.parametrize(
    ("shell", "deployed", "dotenv", "expected"),
    [
        pytest.param("dummy-shell", {}, "", "missing", id="shell-only"),
        pytest.param(None, {"NM_KEY": "dummy-plist"}, "", "present", id="plist-only"),
        pytest.param(
            None, {"NM_KEY": ""}, "NM_KEY=dummy-file\n", "missing", id="empty-override"
        ),
        pytest.param("dummy-shell", None, "NM_KEY=dummy-file\n", None, id="no-plist"),
    ],
)
def test_doctor_uses_service_environment(
    shell, deployed, dotenv, expected, monkeypatch, tmp_path, capsys
):
    monkeypatch.delenv("NM_KEY", raising=False)
    if shell is not None:
        monkeypatch.setenv("NM_KEY", shell)
    (tmp_path / ".env").write_text(dotenv)
    (tmp_path / ".env").chmod(0o600)
    service_dir = tmp_path / "services/hello"
    service_dir.mkdir(parents=True)
    (service_dir / "service.toml").write_text(
        'name = "hello"\nroute = "/hello"\nport = 8101\nsecrets = ["NM_KEY"]\n'
    )
    service = cli.discover(tmp_path)[0]
    plist = tmp_path / "hello.plist"
    if deployed is not None:
        plist.write_bytes(
            plistlib.dumps(
                {
                    "ProgramArguments": service_args(tmp_path, service),
                    "EnvironmentVariables": deployed,
                }
            )
        )

    monkeypatch.setattr("nm_platform.doctor._read_json", lambda *_: {})
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    cli.doctor(
        tmp_path,
        tmp_path,
        {"hello": service},
        tmp_path / "Caddyfile",
        "/example/Tailscale",
        lambda: lambda name: (tmp_path / f"{name}.plist", None),
    )
    output = capsys.readouterr()
    assert "dummy-" not in output.out + output.err
    if expected is None:
        assert "hello launchd config: plist not installed" in output.out
        assert "hello secret NM_KEY" not in output.out
    else:
        assert f"hello secret NM_KEY: {expected}" in output.out


@pytest.mark.parametrize(
    ("root_state", "code", "device"),
    [
        ("absent", 1, None),
        ("file", 1, None),
        ("same", 0, "same device"),
        ("different", 0, "different devices"),
        (None, 0, None),
    ],
)
def test_doctor_checks_artifacts_root(
    root_state, code, device, monkeypatch, tmp_path, capsys
):
    root = tmp_path / "private-blob-root"
    data = tmp_path / "private-data-dir"
    data.mkdir()
    for key in ("NM_ARTIFACTS_DIR", "NM_DATA_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    env = tmp_path / ".env"
    configured_root = root / "absent" if root_state == "different" else root
    env.write_text(
        f'NM_DATA_DIR="{data}"\n'
        + (f'NM_ARTIFACTS_DIR="{configured_root}"\n' if root_state else "")
    )
    env.chmod(0o600)
    if root_state == "file":
        root.touch()
    elif device:
        root.mkdir()
    if root_state == "different":
        monkeypatch.setenv("NM_ARTIFACTS_DIR", str(root))
        real_stat = Path.stat

        def stat(path, **kwargs):
            result = real_stat(path, **kwargs)
            if path == root:
                return SimpleNamespace(
                    st_mode=result.st_mode, st_dev=data.stat().st_dev + 1
                )
            return result

        monkeypatch.setattr(Path, "stat", stat)

    config = tmp_path / "Caddyfile"
    job = tmp_path / "caddy.plist"
    args = ["caddy", "run", "--config", str(config), "--adapter", "caddyfile"]
    job.write_bytes(plistlib.dumps({"ProgramArguments": args}))
    monkeypatch.setattr("nm_platform.doctor._read_json", lambda *_: {})
    monkeypatch.setattr("nm_platform.doctor._caddy_loopback", lambda _: True)
    result = cli.doctor(
        tmp_path,
        tmp_path,
        {},
        config,
        "/example/Tailscale",
        lambda: lambda _: (job, "running"),
    )
    output = capsys.readouterr()
    assert result == code
    assert str(root) not in output.out + output.err
    assert str(data) not in output.out + output.err
    if root_state:
        message = "directory exists" if not code else "expected an existing directory"
        assert f"NM_ARTIFACTS_DIR: {message}" in output.out
    else:
        assert "NM_ARTIFACTS_DIR" not in output.out
    if device:
        assert f"artifact storage: {device}" in output.out
    if root_state == "absent":
        assert not root.exists()
    if root_state is None:
        assert not (data / "artifacts" / "blobs").exists()
