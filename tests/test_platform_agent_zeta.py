import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from nm_platform import agent_zeta


class FakeJobs:
    def __init__(self, path, executable):
        self.path = path
        self.running = executable
        self.started = []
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
    from nm_svc_agent import zeta_client

    monkeypatch.setattr(zeta_client, "socket_path", lambda _: Path("agent.sock"))
    monkeypatch.setattr(agent_zeta, "prepare_state", lambda *_: None)

    def fail(_socket):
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
