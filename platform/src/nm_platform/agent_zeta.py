"""Provision and verify the independently pinned native-agent engine."""

import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from nm_core.agent import ACCOUNT_PROVIDERS, socket_path

from .render import agent_plist

NAME = "agent-zeta"
REMOTE = "https://github.com/hwang2409/zeta"
SHA = re.compile(r"[0-9a-f]{40}")


def private(path):
    if path.resolve() != path:
        raise ValueError("agent state paths must not be symlinks")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.stat().st_uid != os.getuid() or stat.S_IMODE(path.stat().st_mode) != 0o700:
        raise ValueError("agent private directories must be owner-only (0700)")
    return path


def _service(repo, *args, timeout):
    # The current process started before workspace sync installed editable services.
    result = subprocess.run(
        [str(repo / ".venv/bin/python"), "-I", "-m", "nm_svc_agent.provision", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return json.loads(result.stdout)


def _settings(repo, port):
    files = _service(repo, "settings", str(port), timeout=20)
    if (
        not isinstance(files, dict)
        or files.keys() != {"settings.toml", "mcp.json"}
        or not all(isinstance(value, str) for value in files.values())
    ):
        raise ValueError("invalid agent provisioning settings")
    return files


def _environment(data):
    home = data / "agent" / "zeta"
    return {
        "ZETA_HOME": str(home),
        "ZETA_ACCOUNT_HOME": str(data / "agent" / "accounts"),
        "HOME": str(data / "agent" / "home"),
        "PATH": "/usr/bin:/bin",
    }


def login(repo, data, provider, account):
    pin = (repo / "zeta.rev").read_text().strip()
    root = repo / ".cache/zeta-releases"
    release = root / pin
    current = repo / ".cache/zeta"
    executable = release / ".venv/bin/zeta"
    if (
        not SHA.fullmatch(pin)
        or root.resolve() != root
        or release.is_symlink()
        or not current.is_symlink()
        or current.resolve() != release
        or executable.resolve() != executable
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise ValueError("pinned zeta is not provisioned; run bin/nm up agent first")
    _verify_release(release, pin)
    env = _environment(data)
    for name in ("ZETA_HOME", "ZETA_ACCOUNT_HOME", "HOME"):
        private(Path(env[name]))
    args = [str(executable), "login", ACCOUNT_PROVIDERS[provider]]
    if account is not None:
        args += ["--account=" + account]
    return subprocess.run(args, check=False, cwd=env["HOME"], env=env).returncode


def launch(executable, data, provider, model):
    socket = socket_path(data)
    if len(os.fsencode(socket)) >= 104:
        raise ValueError("NM_DATA_DIR is too long for the agent Unix socket")
    env = _environment(data)
    cwd = data / "agent" / "workspace"
    args = [
        str(executable),
        "serve",
        "--socket",
        str(socket),
        "--cwd",
        str(cwd),
        "--provider",
        provider,
        "--no-auto-memory",
    ]
    if model:
        args += ["--model", model]
    return args, env


def prepare_state(args, env, settings, replace):
    for path in [
        args[3],
        args[5],
        env["ZETA_HOME"],
        env["ZETA_ACCOUNT_HOME"],
        env["HOME"],
    ]:
        path = Path(path)
        private(path.parent if path == Path(args[3]) else path)
    for name, value in settings.items():
        replace(Path(env["ZETA_HOME"]) / name, value.encode())


def _git(working, *args):
    return subprocess.run(
        ["/usr/bin/git", "-C", str(working), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()


def _clean(release):
    if (release / ".git").is_symlink() or not (release / ".git").is_dir():
        raise ValueError("invalid cached zeta checkout")
    if _git(release, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("cached zeta checkout has local changes")


def _verify_release(release, pin):
    _clean(release)
    if (
        _git(release, "rev-parse", "HEAD") != pin
        or _git(release, "rev-parse", "--abbrev-ref", "HEAD") != "HEAD"
    ):
        raise ValueError("cached zeta is not detached at the pinned revision")


def install(repo, uv, installed):
    pin = (repo / "zeta.rev").read_text().strip()
    if not SHA.fullmatch(pin):
        raise ValueError("invalid zeta.rev")
    root = repo / ".cache/zeta-releases"
    if root.resolve() != root:
        raise ValueError("invalid zeta release directory")
    root.mkdir(parents=True, exist_ok=True)
    current = repo / ".cache/zeta"
    if current.exists() or current.is_symlink():
        if not current.is_symlink() or current.resolve().parent != root:
            raise ValueError("invalid .cache/zeta checkout link")
        _clean(current.resolve())
    release = root / pin
    if release.is_symlink():
        raise ValueError("invalid pinned zeta checkout")
    if not release.exists():
        with TemporaryDirectory(dir=root) as staging:
            _git(Path(staging), "init", "--quiet")
            _git(Path(staging), "fetch", "--quiet", "--depth=1", REMOTE, pin)
            _git(Path(staging), "checkout", "--quiet", "--detach", pin)
            Path(staging).rename(release)
    _verify_release(release, pin)
    executable = release / ".venv/bin/zeta"
    if not executable.is_file() or release != installed:
        # Do not mutate the environment a running job uses.
        if release == installed:
            raise ValueError("the running zeta release has no executable")
        subprocess.run(
            [uv, "sync", "--project", str(release), "--frozen"],
            cwd=repo,
            check=True,
            timeout=120,
            env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
        )
    if not executable.is_file():
        raise ValueError("pinned zeta executable is missing")
    return release, current, executable


def ready(repo, path, process=None):
    deadline = time.monotonic() + 20
    while (remaining := deadline - time.monotonic()) > 0:
        if process is not None and process.poll() is not None:
            raise ValueError("zeta exited before opening its private socket")
        if path.is_socket():
            try:
                if _service(repo, "probe", str(path), timeout=remaining) is True:
                    return
            except subprocess.TimeoutExpired:
                pass
            break
        time.sleep(min(0.1, remaining))
    raise ValueError("zeta failed private hello or approval enforcement checks")


def scratch_check(repo, executable, settings, provider, model, replace):
    root = repo / ".nm"
    with TemporaryDirectory(dir=root, prefix="a") as directory:
        scratch = Path(directory)
        private(scratch / "agent")
        args, env = launch(executable, scratch, provider, model)
        prepare_state(args, env, settings, replace)
        with subprocess.Popen(
            args,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                ready(repo, Path(args[3]), process)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


def activate(repo, uv, jobs, inspected, data, logs, port, replace):
    path, state = inspected
    previous = path.read_bytes() if path.exists() else None
    installed = None
    if previous:
        installed = Path(plistlib.loads(previous)["ProgramArguments"][0]).parents[2]
    release, current, executable = install(
        repo, uv, installed if state is not None else None
    )
    provider = os.environ.get("NM_AGENT_PROVIDER", "codex")
    model = os.environ.get("NM_AGENT_MODEL", "")
    if provider not in ACCOUNT_PROVIDERS:
        raise ValueError("NM_AGENT_PROVIDER must be codex or claude")
    settings = _settings(repo, port)
    scratch_check(repo, executable, settings, provider, model, replace)
    _activate_job(
        executable,
        repo,
        jobs,
        path,
        state,
        previous,
        data,
        logs,
        settings,
        provider,
        model,
        replace,
    )
    _select_release(release, current, installed)


def _activate_job(
    executable,
    repo,
    jobs,
    path,
    state,
    previous,
    data,
    logs,
    settings,
    provider,
    model,
    replace,
):
    args, env = launch(executable, data, provider, model)
    agent = data / "agent"
    if not agent.exists():
        private(agent)
    home = private(Path(env["ZETA_HOME"]))
    files = [home / name for name in settings]
    if any(p.is_symlink() for p in files):
        raise ValueError("zeta config files must not be symlinks")
    saved = {p: p.read_bytes() if p.exists() else None for p in files}
    try:
        prepare_state(args, env, settings, replace)
        content = agent_plist(NAME, args, repo, logs, env)
        jobs.up(NAME, path, state, content)
        ready(repo, Path(args[3]))
    except OSError, ValueError, subprocess.SubprocessError:
        for p, contents in saved.items():
            if contents is None:
                p.unlink(missing_ok=True)
            else:
                replace(p, contents)
        failed_state = jobs.inspect(NAME)[1]
        if previous and state is not None:
            jobs.up(NAME, path, failed_state, previous)
        else:
            jobs.down(NAME, failed_state)
            if previous:
                replace(path, previous)
            else:
                path.unlink(missing_ok=True)
        raise


def _select_release(release, current, installed):
    old = current.resolve() if current.exists() else None
    prior = current.with_name("zeta-previous")
    if old != release:
        with TemporaryDirectory(dir=current.parent) as stage:
            if old:
                link = Path(stage) / "previous"
                link.symlink_to(old)
                link.replace(prior)
            link = Path(stage) / "current"
            link.symlink_to(release)
            link.replace(current)
    _prune(release.parent, {release, old, installed, prior.resolve()})


def _prune(root, retained):
    for cached in root.iterdir():
        if (
            SHA.fullmatch(cached.name)
            and cached not in retained
            and not cached.is_symlink()
            and cached.is_dir()
        ):
            try:
                _clean(cached)
                shutil.rmtree(cached)
            except OSError, ValueError, subprocess.SubprocessError:
                print(
                    "agent: did not prune a zeta checkout with local changes or unreadable state"
                )
