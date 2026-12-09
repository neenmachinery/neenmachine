import ast
import json
import plistlib
import subprocess
import sys
import time
from importlib.abc import MetaPathFinder
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from nm_platform import agent_zeta


class FakeJobs:
    def __init__(self, path, executable):
        self.path = path
        self.running = executable
        self.started = []
        if executable is not None:
            path.write_bytes(plistlib.dumps({"ProgramArguments": [str(executable)]}))

    def inspect(self, name):
        assert name == agent_zeta.NAME
        return self.path, "running" if self.running else None

    def up(self, name, path, state, content):
        assert (path, state) == self.inspect(name)
        path.write_bytes(content)
        self.running = Path(plistlib.loads(content)["ProgramArguments"][0])
        self.started.append(self.running)


def _release(repo, digit):
    path = repo / ".cache/zeta-releases" / (digit * 40) / ".venv/bin/zeta"
    path.parent.mkdir(parents=True)
    path.touch(mode=0o700)
    return path


def test_first_deploy_without_service_installed(monkeypatch):
    class NoServices(MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname.startswith("nm_svc_"):
                raise ModuleNotFoundError(
                    f"No module named {fullname!r}", name=fullname
                )

    for name in tuple(sys.modules):
        if name.startswith("nm_svc_"):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [NoServices(), *sys.meta_path])
    monkeypatch.setenv("NM_AGENT_PROVIDER", "codex")
    monkeypatch.delenv("NM_AGENT_MODEL", raising=False)

    # macOS limits Unix socket paths to 103 bytes.
    with TemporaryDirectory(dir="/tmp") as directory:
        repo = Path(directory).resolve()
        executable = _release(repo, "a")
        current = repo / ".cache/zeta"
        jobs = FakeJobs(repo / "agent.plist", None)
        data = repo / "data"
        socket = data / "agent/s/z"
        monkeypatch.setattr(
            agent_zeta,
            "install",
            lambda *_: (executable.parents[2], current, executable),
        )
        monkeypatch.setattr(agent_zeta, "scratch_check", lambda *_: None)
        monkeypatch.setattr(Path, "is_socket", lambda path: path == socket)

        commands = []
        popen = subprocess.Popen

        def service(args, **kwargs):
            assert args[:4] == [
                str(repo / ".venv/bin/python"),
                "-I",
                "-m",
                "nm_svc_agent.provision",
            ]
            assert kwargs["cwd"] == repo
            commands.append(args[4:])
            if args[4:] == ["settings", "8100"]:
                result = {"settings.toml": "settings", "mcp.json": "mcp"}
            else:
                assert args[4:] == ["probe", str(socket)]
                result = True
            return popen(
                [sys.executable, "-I", "-c", f"print({json.dumps(result)!r})"],
                **kwargs,
            )

        monkeypatch.setattr(subprocess, "Popen", service)
        try:
            agent_zeta.activate(
                repo,
                "uv",
                jobs,
                jobs.inspect(agent_zeta.NAME),
                data,
                repo / "logs",
                8100,
                Path.write_bytes,
            )
        except ModuleNotFoundError as exc:
            assert jobs.path.exists(), (
                f"first deploy did not produce the agent plist: {exc}"
            )
            raise
        assert plistlib.loads(jobs.path.read_bytes())["ProgramArguments"] == [
            str(executable),
            "serve",
            "--socket",
            str(socket),
            "--cwd",
            str(data / "agent/workspace"),
            "--provider",
            "codex",
            "--no-auto-memory",
        ]
        assert commands == [["settings", "8100"], ["probe", str(socket)]]
        assert (data / "agent/zeta/settings.toml").read_text() == "settings"
        assert current.resolve() == executable.parents[2]


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ("import time; time.sleep(25)", "timed out"),
        ("sys.exit(1)", "exited with status 1"),
        ("print('not JSON')", "returned invalid JSON"),
        ("print('true' + ' ' * (256 * 1024))", "stdout exceeded 256 KiB"),
        ("print('{}')", "returned an invalid result"),
    ],
    ids=["timeout", "nonzero", "bad-json", "oversized", "wrong-shape"],
)
def test_ready_reports_helper_failure(tmp_path, monkeypatch, script, reason):
    popen = subprocess.Popen
    processes = []

    def fake_helper(args, **kwargs):
        assert args[4:] == ["probe", str(tmp_path / "z")]
        process = popen(
            [
                sys.executable,
                "-I",
                "-c",
                "import sys; sys.stderr.write('discard me' + 'x' * 4096 + "
                "'\\nModuleNotFoundError: fake dependency\\x1b\\n'); sys.stderr.flush(); "
                + script,
            ],
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_helper)
    monkeypatch.setattr(Path, "is_socket", lambda _: True)
    if reason == "timed out":
        # Shorten the public readiness deadline without changing the process clock.
        clock = iter([time.monotonic() - 19])
        monkeypatch.setattr(
            agent_zeta,
            "time",
            SimpleNamespace(monotonic=lambda: next(clock, time.monotonic())),
        )
    try:
        agent_zeta.ready(tmp_path, tmp_path / "z")
    except (ValueError, subprocess.CalledProcessError) as exc:
        assert isinstance(exc, ValueError) and str(exc).startswith(
            f"agent provisioning helper (probe) {reason}"
        ), f"expected the probe failure reason, got {exc!r}"
        message = str(exc)
        assert "ModuleNotFoundError: fake dependency" in message
        assert "discard me" not in message and "\x1b" not in message
        assert len(message) <= 2048 + 100
        assert all(process.returncode is not None for process in processes)
    else:
        pytest.fail("accepted a broken probe helper response")


def test_platform_does_not_import_service_packages():
    source = Path(agent_zeta.__file__).resolve().parents[1]
    for path in source.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            assert not any(name.startswith("nm_svc_") for name in names), (
                f"{path.relative_to(source)}:{node.lineno}: platform imports a service"
            )


def test_failed_readiness_restores_previous_job_and_checkout(tmp_path, monkeypatch):
    old, new = (_release(tmp_path, digit) for digit in "ab")
    current = tmp_path / ".cache/zeta"
    current.symlink_to(old.parents[2])
    jobs = FakeJobs(tmp_path / "agent.plist", old)
    previous = jobs.path.read_bytes()
    monkeypatch.setattr(
        agent_zeta, "install", lambda *_: (new.parents[2], current, new)
    )
    monkeypatch.setattr(agent_zeta, "scratch_check", lambda *_: None)
    # No socket is opened by the fake, so its actual location does not matter.
    monkeypatch.setattr(agent_zeta, "socket_path", lambda _: Path("agent.sock"))
    monkeypatch.setattr(
        agent_zeta, "_service", lambda *_, **__: {"settings.toml": "test"}
    )
    monkeypatch.setattr(agent_zeta, "prepare_state", lambda *_: None)

    def fail(_repo, _socket):
        assert jobs.running == new
        raise ValueError("not ready")

    monkeypatch.setattr(agent_zeta, "ready", fail)
    with pytest.raises(ValueError, match="not ready"):
        agent_zeta.activate(
            tmp_path,
            "uv",
            jobs,
            jobs.inspect(agent_zeta.NAME),
            tmp_path / "data",
            tmp_path / "logs",
            8100,
            Path.write_bytes,
        )
    assert jobs.started == [new, old]
    assert jobs.path.read_bytes() == previous
    assert jobs.running == old
    assert current.resolve() == old.parents[2]


def test_prune_keeps_current_previous_and_running_by_exact_sha(tmp_path, monkeypatch):
    current, previous, running, unused = [
        _release(tmp_path, digit).parents[2] for digit in "abcd"
    ]
    root = current.parent
    link = root.parent / "zeta"
    link.symlink_to(current)
    prior = link.with_name("zeta-previous")
    prior.symlink_to(previous)
    prefix = root / unused.name[:39]
    suffix = root / (unused.name + "-staging")
    prefix.mkdir()
    suffix.mkdir()
    symlink = root / ("e" * 40)
    symlink.symlink_to(unused)
    monkeypatch.setattr(agent_zeta, "_clean", lambda _release: None)
    agent_zeta._select_release(current, link, running)
    assert link.resolve() == current
    assert prior.resolve() == previous
    assert set(root.iterdir()) == {current, previous, running, prefix, suffix, symlink}


@pytest.mark.parametrize(
    ("provider", "mapped", "account"),
    [("claude", "anthropic", "work"), ("codex", "codex", None)],
)
def test_agent_login_uses_pinned_executable_and_private_environment(
    tmp_path, monkeypatch, provider, mapped, account
):
    executable = _release(tmp_path, "a")
    release = executable.parents[2]
    (tmp_path / "zeta.rev").write_text(release.name)

    def verify(actual, pin):
        assert (actual, pin) == (release, release.name)

    monkeypatch.setattr(agent_zeta, "_verify_release", verify)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-be-inherited")
    data = tmp_path / "data"
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(agent_zeta.subprocess, "run", run)
    with pytest.raises(ValueError, match="bin/nm up agent"):
        agent_zeta.login(tmp_path, data, provider, account)
    assert calls == []

    (release.parent.parent / "zeta").symlink_to(release)
    assert agent_zeta.login(tmp_path, data, provider, account) == 7
    env = {
        "HOME": str(data / "agent/home"),
        "PATH": "/usr/bin:/bin",
        "ZETA_HOME": str(data / "agent/zeta"),
        "ZETA_ACCOUNT_HOME": str(data / "agent/accounts"),
    }
    options = [f"--account={account}"] if account else []
    assert calls == [
        (
            [str(executable), "login", mapped, *options],
            {"check": False, "env": env, "cwd": env["HOME"]},
        )
    ]
    assert Path(env["ZETA_ACCOUNT_HOME"]).stat().st_mode & 0o777 == 0o700
