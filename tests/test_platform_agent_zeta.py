import ast
import fcntl
import json
import os
import plistlib
import subprocess
import sys
import time
from importlib.abc import MetaPathFinder
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from nm_core.agent import (
    CODE_AGENT_PROFILES,
    MAX_LEARNED_BYTES,
    OVERLAY_SENTINEL,
    compose_overlay,
    split_overlay,
)
from nm_platform import agent_zeta, mcp_env

PROFILES = {name: f"profile {name}" for name in CODE_AGENT_PROFILES}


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
        self.running = Path(
            agent_zeta.engine(plistlib.loads(content)["ProgramArguments"])
        )
        self.started.append(self.running)

    def down(self, name, state):
        assert state == self.inspect(name)[1]
        self.running = None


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
                result = {
                    "settings.toml": "settings",
                    "nm_mcp_server": {"url": "managed"},
                    "AGENTS.md": "rules",
                    **PROFILES,
                }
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
            str(repo / ".venv/bin/python"),
            "-I",
            "-m",
            "nm_platform.mcp_env",
            str(data / "agent/mcp.env"),
            "--",
            str(executable),
            "serve",
            "--socket",
            str(socket),
            "--cwd",
            str(data / "agent/workspace"),
            "--provider",
            "codex",
        ]
        assert commands == [["settings", "8100"], ["probe", str(socket)]]
        assert (data / "agent/zeta/settings.toml").read_text() == "settings"
        for name, text in PROFILES.items():
            assert (data / "agent/zeta" / name).read_text() == text
        assert (data / "agent/zeta/AGENTS.md").read_text() == compose_overlay(
            "rules", ""
        )
        assert json.loads((data / "agent/zeta/mcp.json").read_text()) == {
            "servers": {"nm": {"url": "managed"}}
        }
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


def test_settings_helper_prints_stderr_tail_on_success(tmp_path, monkeypatch, capsys):
    popen = subprocess.Popen
    payload = {
        "settings.toml": "settings",
        "nm_mcp_server": {"url": "managed"},
        "AGENTS.md": "rules",
        **PROFILES,
    }

    def fake_helper(args, **kwargs):
        assert args[4:] == ["settings", "8100"]
        script = (
            "import sys; "
            "sys.stderr.write('relay node dispatch dormant: sender_conflict\\n'); "
            "sys.stderr.flush(); "
            f"print({json.dumps(payload)!r})"
        )
        return popen([sys.executable, "-I", "-c", script], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_helper)
    result = agent_zeta._service(tmp_path, "settings", "8100", timeout=5)
    assert result == payload
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "agent: relay node dispatch dormant: sender_conflict\n"


def test_mcp_secret_writes_the_engine_mcp_env(tmp_path):
    # NM-303: the data root, not data/agent, goes to mcp_env_path.
    data = tmp_path / "data"
    (data / "agent").mkdir(parents=True, mode=0o700)
    agent_zeta.mcp_secret(data, "EXA_API_KEY", "secret-value")
    assert mcp_env.read(data / "agent" / "mcp.env") == {"EXA_API_KEY": "secret-value"}
    assert not (data / "agent" / "agent").exists()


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


@pytest.mark.parametrize("same_release", [True, False])
def test_failed_readiness_only_restarts_same_release(
    tmp_path, monkeypatch, same_release
):
    old = _release(tmp_path, "a")
    new = old if same_release else _release(tmp_path, "b")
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
    assert jobs.started == ([new, old] if same_release else [new])
    assert jobs.running == (old if same_release else None)
    assert jobs.path.read_bytes() == previous
    assert current.resolve() == old.parents[2]


MANAGED = {
    "nm_mcp_server": {"url": "new"},
    "settings.toml": "s",
    "AGENTS.md": "a",
    **PROFILES,
}


@pytest.fixture
def short():
    # macOS limits Unix socket paths to 103 bytes; pytest's tmp_path is longer.
    with TemporaryDirectory(dir="/tmp") as directory:
        yield Path(directory).resolve()


def _scratch_home(tmp_path, mcp=None):
    args, env = agent_zeta.launch(tmp_path / "zeta", tmp_path / "data", "codex", "")
    home = Path(env["ZETA_HOME"])
    if mcp is not None:
        agent_zeta.private(home)
        (home / "mcp.json").write_bytes(mcp)
    return args, env, home / "mcp.json"


def test_provisioning_replaces_only_the_nm_server(short):
    user = {
        "version": 2,
        "servers": {
            "linear": {"command": "linear-mcp", "env": {"KEY": "${LINEAR_API_KEY}"}},
            "nm": {"url": "old", "enabled": False},
            "docs": {"url": "https://example.invalid/mcp", "auth": {"type": "oauth"}},
        },
    }
    args, env, mcp = _scratch_home(short, json.dumps(user).encode())
    agent_zeta.prepare_state(args, env, MANAGED, Path.write_bytes)
    assert json.loads(mcp.read_bytes()) == {
        "version": 2,
        "servers": {**user["servers"], "nm": {"url": "new"}},
    }, "provisioning dropped or changed a user MCP server or key"
    assert (mcp.parent / ".mcp.json.lock").exists()


@pytest.mark.parametrize(
    "raw",
    [b"{not json", b"[]", b'{"servers": []}', b"\xff"],
    ids=["syntax", "array", "servers-array", "not-utf8"],
)
def test_provisioning_refuses_malformed_mcp_config_unchanged(short, raw):
    args, env, mcp = _scratch_home(short, raw)
    with pytest.raises(ValueError, match="not a valid MCP config"):
        agent_zeta.prepare_state(args, env, MANAGED, Path.write_bytes)
    assert mcp.read_bytes() == raw, "malformed mcp.json was overwritten"
    assert not (mcp.parent / "settings.toml").exists()


@pytest.mark.parametrize("zeta_writes", [False, True])
def test_failed_activation_restores_exact_mcp_bytes(short, monkeypatch, zeta_writes):
    executable = _release(short, "a")
    current = short / ".cache/zeta"
    current.symlink_to(executable.parents[2])
    jobs = FakeJobs(short / "agent.plist", executable)
    data = short / "data"
    previous = b'{ "servers" : {"extra": {"command": "x"}, "nm": {"url": "old"}} }'
    _, _, mcp = _scratch_home(short, previous)
    (mcp.parent / "storage-format.json").write_bytes(b'{"writer_epoch":26}\n')
    monkeypatch.setattr(
        agent_zeta, "install", lambda *_: (executable.parents[2], current, executable)
    )
    monkeypatch.setattr(agent_zeta, "scratch_check", lambda *_: None)
    monkeypatch.setattr(agent_zeta, "_service", lambda *_, **__: MANAGED)
    seen = []

    later = b'{"servers": {"nm": {"url": "new"}, "added": {"command": "y"}}}'

    def fail(_repo, _socket):
        seen.append(json.loads(mcp.read_bytes())["servers"]["nm"])
        if zeta_writes:  # the tools view adds a server while the engine starts
            mcp.write_bytes(later)
        raise ValueError("not ready")

    monkeypatch.setattr(agent_zeta, "ready", fail)
    with pytest.raises(ValueError, match="not ready"):
        agent_zeta.activate(
            short,
            "uv",
            jobs,
            jobs.inspect(agent_zeta.NAME),
            data,
            short / "logs",
            8100,
            Path.write_bytes,
        )
    assert seen == [{"url": "new"}]
    assert mcp.read_bytes() == (later if zeta_writes else previous), (
        "rollback overwrote a later mcp.json write"
    )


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
    home = data / "agent/zeta"
    home.mkdir(parents=True, mode=0o700)
    manifest = home / "storage-format.json"
    manifest.write_bytes(b'{"writer_epoch":20}\n')
    with pytest.raises(ValueError, match="is at epoch 20"):
        agent_zeta.login(tmp_path, data, provider, account)
    assert calls == []
    assert not (data / "agent/accounts").exists()
    manifest.write_bytes(b'{"writer_epoch":26}\n')
    assert agent_zeta.login(tmp_path, data, provider, account) == 7
    # The exact hosted environment is pinned in test_native_agent.
    env = agent_zeta.zeta_environment(data)
    assert {k: env[k] for k in ("HOME", "ZETA_HOME", "ZETA_ACCOUNT_HOME")} == {
        "HOME": str(data / "agent/home"),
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


def test_agent_relay_enroll_reads_token_in_zeta_at_the_gateway_origin(
    tmp_path, monkeypatch
):
    executable = _release(tmp_path, "a")
    release = executable.parents[2]
    (tmp_path / "zeta.rev").write_text(release.name)
    (release.parent.parent / "zeta").symlink_to(release)
    monkeypatch.setattr(agent_zeta, "_verify_release", lambda *_: None)
    data = tmp_path / "data"
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(agent_zeta.subprocess, "run", run)
    gateway = "https://machine.example.ts.net"
    assert agent_zeta.relay_enroll(tmp_path, data, "nm-agent", gateway) == 0
    # The exact hosted environment is pinned in test_native_agent.
    env = agent_zeta.zeta_environment(data)
    assert {k: env[k] for k in ("HOME", "ZETA_HOME", "ZETA_ACCOUNT_HOME")} == {
        "HOME": str(data / "agent/home"),
        "ZETA_HOME": str(data / "agent/zeta"),
        "ZETA_ACCOUNT_HOME": str(data / "agent/accounts"),
    }
    # No token argument and no captured stdin: zeta prompts, hidden, or reads one line.
    assert calls == [
        (
            [
                str(executable),
                "relay",
                "enroll",
                "--server",
                "https://machine.example.ts.net",
                "--machine",
                "nm-agent",
            ],
            {"check": False, "env": env, "cwd": env["HOME"]},
        )
    ]


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b'{"writer_epoch":20}\n', "is at epoch 20"),
        (b'{"writer_epoch":21}\n', "is at epoch 21"),
        (b'{"writer_epoch":22}\n', "is at epoch 22"),
        (b'{"writer_epoch":23}\n', "is at epoch 23"),
        (b'{"writer_epoch":24}\n', "is at epoch 24"),
        (b'{"writer_epoch":25}\n', "is at epoch 25"),
        (b'{"writer_epoch":19}', "unexpected epoch"),
        (b'{"writer_epoch":27}', "unexpected epoch"),
        (b'{"writer_epoch":-1}', "invalid"),
        (b'{"writer_epoch":20.0}', "invalid"),
        (b'{"writer_epoch":"20"}', "invalid"),
        (b'{"writer_epoch":true}', "invalid"),
        (b'{"writer_epoch":NaN}', "invalid"),
        (b'{"writer_epoch":19,"writer_epoch":20}', "invalid"),
        (b'{"writer_epoch":20,"unknown":0}', "invalid"),
        (b'{"writer_epoch":20}{}', "invalid"),
        (b' {"writer_epoch":20}', "invalid"),
        (b"\xff", "invalid"),
        (b"[]", "invalid"),
        (b"[" * 3000, "invalid"),
        (b'{"writer_epoch":20}' + b" " * 4096, "invalid"),
        (None, "missing"),
    ],
)
def test_activate_refuses_storage_before_provision(tmp_path, monkeypatch, raw, error):
    repo = tmp_path / "test repo"
    repo.mkdir()
    pin = "b" * 40
    (repo / "zeta.rev").write_text(f"{pin}\n")
    data = tmp_path / "test data"
    home = data / "agent/zeta"
    home.mkdir(parents=True)
    (home / "sessions").mkdir()
    manifest = home / "storage-format.json"
    if raw is not None:
        manifest.write_bytes(raw)
    monkeypatch.setattr(
        agent_zeta,
        "install",
        lambda *_: pytest.fail("provisioned before storage check"),
    )
    with pytest.raises(ValueError, match=error) as exc:
        agent_zeta.activate(
            repo,
            None,
            None,
            (repo / "agent.plist", None),
            data,
            None,
            8100,
            None,
        )
    if error.startswith("is at epoch"):
        epoch = error.rsplit(" ", 1)[1]
        executable = repo / ".cache/zeta-releases" / pin / ".venv/bin/zeta"
        assert str(exc.value) == (
            f"{home} is at epoch {epoch}; stop agent and agent-zeta with bin/nm down agent, "
            "verify a full owner-only backup, and verify the exact pinned release. "
            "If absent, provision and verify that exact release offline first. "
            "With both jobs stopped, run offline:\n"
            f"env 'ZETA_HOME={home}' '{executable}' storage-format advance "
            f"--expected-epoch {epoch} --target-epoch 26"
        )
    assert (manifest.read_bytes() if manifest.exists() else None) == raw


@pytest.mark.parametrize("kind", ["absent", "empty", "epoch26"])
def test_activate_allows_new_or_current_storage(tmp_path, monkeypatch, kind):
    data = tmp_path / "data"
    home = data / "agent/zeta"
    if kind != "absent":
        home.mkdir(parents=True)
    if kind == "epoch26":
        (home / "storage-format.json").write_bytes(b'{"writer_epoch":26}\n')

    class ReachedInstall(Exception):
        pass

    def install(*_):
        raise ReachedInstall

    monkeypatch.setattr(agent_zeta, "install", install)
    with pytest.raises(ReachedInstall):
        agent_zeta.activate(
            tmp_path,
            None,
            None,
            (tmp_path / "agent.plist", None),
            data,
            None,
            8100,
            None,
        )


@pytest.mark.parametrize(
    "kind", ["symlink", "dangling", "fifo", "directory", "hardlink", "parent-link"]
)
def test_activate_refuses_unsafe_storage_input(tmp_path, kind):
    data = tmp_path / "data"
    home = data / "agent/zeta"
    outside = tmp_path / "outside"
    outside.write_bytes(b'{"writer_epoch":20}\n')
    manifest = home / "storage-format.json"
    if kind == "parent-link":
        data.symlink_to(tmp_path / "missing")
    else:
        home.mkdir(parents=True)
        if kind == "symlink":
            manifest.symlink_to(outside)
        elif kind == "dangling":
            manifest.symlink_to(outside.with_name("missing"))
        elif kind == "fifo":
            os.mkfifo(manifest)
        elif kind == "hardlink":
            os.link(outside, manifest)
        else:
            manifest.mkdir()
    with pytest.raises(ValueError, match="manifest|storage-format.json|symlink"):
        agent_zeta.activate(
            tmp_path,
            None,
            None,
            (tmp_path / "agent.plist", None),
            data,
            None,
            8100,
            None,
        )
    assert outside.read_bytes() == b'{"writer_epoch":20}\n'


def test_scratch_probe_requires_main_thread_features(tmp_path):
    from nm_svc_agent.zeta_client import Unavailable, probe
    from test_native_agent_main_runner import run_peer

    async def check(peer, socket):
        await probe(socket)
        peer.extra_features.remove("idempotent_new_session_v1")
        with pytest.raises(Unavailable) as error:
            await probe(socket)
        assert error.value.cause == "protocol_mismatch"

    run_peer(tmp_path, check)


def test_relay_server_is_the_gateway_origin_not_the_pages_listener():
    from nm_platform.serve import gateway_origin

    pages = {"NM_PAGES_ORIGIN": "https://Machine.example.ts.net:10000"}
    assert gateway_origin(pages) == "https://machine.example.ts.net"
    with pytest.raises(ValueError, match="NM_PAGES_ORIGIN"):
        gateway_origin({})


def test_memory_profile_refuses_running_engine_and_switches_once(tmp_path, monkeypatch):
    data = tmp_path / "data"
    executable = tmp_path / "zeta"
    monkeypatch.setattr(
        agent_zeta,
        "_private_zeta",
        lambda repo, d: (executable, agent_zeta.zeta_environment(d)),
    )
    profile = ["zeta"]
    calls = []

    def run(args, **kwargs):
        calls.append(args[2:])
        if args[2] == "discover":
            out = {"project_id": "p_1"}
        elif "set-profile" in args:
            profile[0] = args[6]
            out = {}
        else:
            out = {"schema": {"profile": profile[0]}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(agent_zeta.subprocess, "run", run)
    with pytest.raises(ValueError, match="bin/nm down agent"):
        agent_zeta.memory_profile(tmp_path, data, "running")
    assert calls == []
    assert agent_zeta.memory_profile(tmp_path, data, None) == 0
    assert calls[-1] == [
        "memory",
        "p_1",
        "schema",
        "set-profile",
        "messaging",
        "--map-kind=brief=people",
        "--map-kind=decisions=preferences",
        "--map-kind=state=threads",
        "--map-kind=backlog=commitments",
        "--resolve-kind=changelog",
    ]
    calls.clear()
    assert agent_zeta.memory_profile(tmp_path, data, None) == 0
    assert all("set-profile" not in call for call in calls)
    assert calls[0] == ["discover", str(data / "agent/workspace")]


@pytest.mark.parametrize(
    "fail",
    ["timeout", "format-1"],
)
def test_memory_profile_failures_are_clean_errors(tmp_path, monkeypatch, fail):
    # cli.main prints a ValueError as `nm: ...`; anything else is a traceback.
    executable = tmp_path / "zeta"
    monkeypatch.setattr(
        agent_zeta,
        "_private_zeta",
        lambda repo, d: (executable, agent_zeta.zeta_environment(d)),
    )

    def run(args, **kwargs):
        if args[2] == "discover":
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"project_id": "p_1"}), stderr=""
            )
        if fail == "timeout":
            raise agent_zeta.subprocess.TimeoutExpired(args, 60)
        # A format-1 project's memory view has `files`, no `schema`.
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"brief.md": ""}), stderr=""
        )

    monkeypatch.setattr(agent_zeta.subprocess, "run", run)
    with pytest.raises(ValueError, match="timed out|format 1"):
        agent_zeta.memory_profile(tmp_path, tmp_path / "data", None)


# ---- NM-265 S6: provisioning rewrites only the base of AGENTS.md ----

LEARNED = "- Show full ticket bodies.\n"


def _instructions(short, raw=None):
    args, env, _mcp = _scratch_home(short)
    path = Path(env["ZETA_HOME"]) / "AGENTS.md"
    if raw is not None:
        agent_zeta.private(path.parent)
        path.write_bytes(raw)
    return args, env, path


def _managed(base):
    return {**MANAGED, "AGENTS.md": base}


@pytest.mark.parametrize(
    "existing",
    [None, b"You are zeta, a helpful agent.\n", b"old rules\n"],
    ids=["absent", "zeta-seeded", "pre-overlay"],
)
def test_provisioning_seeds_an_empty_learned_part(short, existing):
    args, env, path = _instructions(short, existing)
    agent_zeta.prepare_state(args, env, _managed("new rules\n"), Path.write_bytes)
    assert path.read_text() == compose_overlay("new rules\n", "")
    assert (path.parent / ".home-instruction.lock").exists()


def test_provisioning_keeps_the_learned_part_byte_exact(short):
    args, env, path = _instructions(
        short, compose_overlay("old rules\n", LEARNED).encode()
    )
    agent_zeta.prepare_state(args, env, _managed("new rules\n"), Path.write_bytes)
    assert path.read_text() == compose_overlay("new rules\n", LEARNED), (
        "provisioning dropped or changed the learned part"
    )
    agent_zeta.prepare_state(args, env, _managed("newer rules\n"), Path.write_bytes)
    assert split_overlay(path.read_text()) == ("newer rules\n", LEARNED)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (
            compose_overlay("rules", LEARNED) + OVERLAY_SENTINEL + "\n",
            "no single learned part",
        ),
        (
            compose_overlay("rules", LEARNED).replace("never override", "override"),
            "no single learned part",
        ),
        (compose_overlay("rules", "# Channels\nanything goes\n"), "protected rule"),
        (compose_overlay("rules", "# Mine\n- x\n"), "top-level heading"),
        (compose_overlay("rules", "x" * MAX_LEARNED_BYTES + "\n"), "over 16384 bytes"),
        (compose_overlay("rules", LEARNED).encode() + b"\xff", "not UTF-8"),
    ],
    ids=["sentinel-twice", "header-edited", "protected", "heading", "size", "utf8"],
)
def test_provisioning_refuses_a_malformed_learned_part_unchanged(short, raw, reason):
    raw = raw if isinstance(raw, bytes) else raw.encode()
    args, env, path = _instructions(short, raw)
    with pytest.raises(ValueError) as caught:
        agent_zeta.prepare_state(args, env, _managed("new rules\n"), Path.write_bytes)
    message = str(caught.value)
    assert message.startswith("$NM_DATA_DIR/agent/zeta/AGENTS.md: ")
    assert reason in message
    assert "below the line" in message and "rerun bin/nm up agent" in message
    assert "/agent or" not in message and str(Path.home()) not in message
    assert path.read_bytes() == raw, "a malformed learned part was overwritten"
    assert not (path.parent / "settings.toml").exists()


def test_provisioning_waits_for_zeta_home_instruction_lock(short, monkeypatch):
    raw = compose_overlay("old rules\n", LEARNED).encode()
    args, env, path = _instructions(short, raw)
    monkeypatch.setattr(agent_zeta, "LOCK_SECONDS", 0.05)
    # zeta holds the lock: provisioning never interleaves with its write.
    with (path.parent / ".home-instruction.lock").open("a+") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        with pytest.raises(ValueError, match="busy"):
            agent_zeta.prepare_state(
                args, env, _managed("new rules\n"), Path.write_bytes
            )
    assert path.read_bytes() == raw


@pytest.mark.parametrize("approved_write", [False, True])
def test_failed_activation_restores_agents_md_only_if_unchanged(
    short, monkeypatch, approved_write
):
    executable = _release(short, "a")
    current = short / ".cache/zeta"
    current.symlink_to(executable.parents[2])
    jobs = FakeJobs(short / "agent.plist", executable)
    data = short / "data"
    previous = compose_overlay("old rules\n", LEARNED).encode()
    _, _, path = _instructions(short, previous)
    (path.parent / "storage-format.json").write_bytes(b'{"writer_epoch":26}\n')
    monkeypatch.setattr(
        agent_zeta, "install", lambda *_: (executable.parents[2], current, executable)
    )
    monkeypatch.setattr(agent_zeta, "scratch_check", lambda *_: None)
    monkeypatch.setattr(agent_zeta, "_service", lambda *_, **__: _managed("new\n"))
    later = compose_overlay("new\n", "- A later approved preference.\n").encode()
    seen = []

    def fail(_repo, _socket):
        seen.append(path.read_bytes())
        if approved_write:  # an approved prompt change lands while it starts
            path.write_bytes(later)
        raise ValueError("not ready")

    monkeypatch.setattr(agent_zeta, "ready", fail)
    with pytest.raises(ValueError, match="not ready"):
        agent_zeta.activate(
            short,
            "uv",
            jobs,
            jobs.inspect(agent_zeta.NAME),
            data,
            short / "logs",
            8100,
            Path.write_bytes,
        )
    assert seen == [compose_overlay("new\n", LEARNED).encode()]
    assert path.read_bytes() == (later if approved_write else previous), (
        "rollback reverted a later approved prompt change"
    )
