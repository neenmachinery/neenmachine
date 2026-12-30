"""Provision and verify the independently pinned native-agent engine."""

import fcntl
import json
import os
import plistlib
import re
import selectors
import shlex
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from nm_core.agent import (
    ACCOUNT_PROVIDERS,
    CODE_AGENT_PROFILES,
    OVERLAY_SENTINEL,
    OverlayError,
    check_learned,
    compose_overlay,
    github_dir,
    mcp_env_path,
    socket_path,
    split_overlay,
    workspace_path,
    zeta_environment,
)

from . import hosted_github, mcp_env
from .render import agent_plist

NAME = "agent-zeta"
REMOTE = "https://github.com/hwang2409/zeta"
SHA = re.compile(r"[0-9a-f]{40}")
# Provisioning owns these home files whole; in mcp.json it owns only `servers.nm`,
# and in AGENTS.md only the base before the learned part (NM-265 S6).
CONFIG_FILES = ("settings.toml", *CODE_AGENT_PROFILES)
INSTRUCTIONS_FILE = "AGENTS.md"
MCP_FILE = "mcp.json"


def private(path):
    if path.resolve() != path:
        raise ValueError("agent state paths must not be symlinks")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.stat().st_uid != os.getuid() or stat.S_IMODE(path.stat().st_mode) != 0o700:
        raise ValueError("agent private directories must be owner-only (0700)")
    return path


def _service(repo, step, value, *, timeout):
    stdout = bytearray()
    stderr = b""
    limit = 256 * 1024

    def stderr_tail():
        text = stderr.decode("utf-8", errors="replace")
        return "".join(c if c.isprintable() else " " for c in text).strip()

    def failure(reason):
        tail = stderr_tail()
        return ValueError(
            f"agent provisioning helper ({step}) {reason}"
            + (f": {tail}" if tail else "")
        )

    # Start a fresh interpreter after workspace sync installed editable services.
    deadline = time.monotonic() + timeout
    try:
        with (
            selectors.DefaultSelector() as pipes,
            subprocess.Popen(
                [
                    str(repo / ".venv/bin/python"),
                    "-I",
                    "-m",
                    "nm_svc_agent.provision",
                    step,
                    value,
                ],
                cwd=repo,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as process,
        ):
            try:
                # Drain both pipes without buffering more than the limits.
                pipes.register(process.stderr, selectors.EVENT_READ)
                pipes.register(process.stdout, selectors.EVENT_READ)
                while pipes.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not (readable := pipes.select(remaining)):
                        raise failure("timed out")
                    for key, _ in readable:
                        is_stdout = key.fileobj is process.stdout
                        size = (
                            min(16384, limit - len(stdout) + 1) if is_stdout else 16384
                        )
                        chunk = os.read(key.fd, size)
                        if not chunk:
                            pipes.unregister(key.fileobj)
                        elif not is_stdout:
                            stderr = (stderr + chunk)[-2048:]
                        elif len(stdout) + len(chunk) > limit:
                            raise failure("stdout exceeded 256 KiB")
                        else:
                            stdout.extend(chunk)
                status = process.wait(timeout=max(0, deadline - time.monotonic()))
            finally:
                if process.returncode is None:
                    process.kill()
    except subprocess.TimeoutExpired:
        raise failure("timed out") from None
    except OSError as exc:
        raise failure(f"could not run: {exc.strerror}") from None
    if status:
        raise failure(f"exited with status {status}")
    try:
        result = json.loads(stdout)
    except ValueError, RecursionError:
        raise failure("returned invalid JSON") from None
    if step == "probe":
        valid = isinstance(result, bool)
    else:
        valid = (
            isinstance(result, dict)
            and result.keys() == {*CONFIG_FILES, INSTRUCTIONS_FILE, "nm_mcp_server"}
            and all(
                isinstance(result[name], str)
                for name in (*CONFIG_FILES, INSTRUCTIONS_FILE)
            )
            and isinstance(result["nm_mcp_server"], dict)
        )
    if not valid:
        raise failure("returned an invalid result")
    if step == "settings":
        tail = stderr_tail()
        if tail:
            print(f"agent: {tail}", file=sys.stderr)
    return result


# Storage writer epoch for zeta.rev. A pin that changes it must review rollout.
STORAGE_EPOCH = 26
# The oldest home epoch the pin advances in one offline step (20->26 ... 25->26).
ADVANCE_FROM = 20
_STORAGE_HINT = "keep agent stopped and inspect or restore the complete zeta home"


def _pinned_release(repo):
    pin = (repo / "zeta.rev").read_text().strip()
    if not SHA.fullmatch(pin):
        raise ValueError("invalid zeta.rev")
    return repo / ".cache/zeta-releases" / pin


def _read_storage_epoch(manifest):
    try:
        fd = os.open(manifest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError(f"cannot safely open {manifest}; {_STORAGE_HINT}") from None

    def single_field(pairs):
        if len(pairs) != 1:
            raise ValueError
        return dict(pairs)

    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError
        text = raw.decode()
        value, end = json.JSONDecoder(object_pairs_hook=single_field).raw_decode(text)
        if text[end:].strip() or not isinstance(value, dict):
            raise ValueError
        epoch = value.get("writer_epoch")
        if type(epoch) is not int or epoch < 0:
            raise ValueError
    except OSError, ValueError, RecursionError:
        raise ValueError(f"invalid {manifest}; {_STORAGE_HINT}") from None
    return epoch


def _check_storage(repo, home):
    if home.resolve() != home:
        raise ValueError("agent zeta home must not be a symlink or traverse symlinks")
    manifest = home / "storage-format.json"
    epoch = _read_storage_epoch(manifest)
    if epoch is None:
        try:
            first_entry = next(home.iterdir(), None)
        except FileNotFoundError:
            return
        if first_entry is None:
            return
        raise ValueError(f"missing {manifest} in a nonempty home; {_STORAGE_HINT}")
    if ADVANCE_FROM <= epoch < STORAGE_EPOCH:
        executable = _pinned_release(repo) / ".venv/bin/zeta"
        raise ValueError(
            f"{home} is at epoch {epoch}; stop agent and agent-zeta with bin/nm down agent, "
            "verify a full owner-only backup, and verify the exact pinned release. "
            "If absent, provision and verify that exact release offline first. "
            "With both jobs stopped, run offline:\n"
            f"env {shlex.quote(f'ZETA_HOME={home}')} {shlex.quote(str(executable))} "
            f"storage-format advance --expected-epoch {epoch} --target-epoch {STORAGE_EPOCH}"
        )
    if epoch != STORAGE_EPOCH:
        raise ValueError(
            f"unexpected epoch in {manifest} (need {STORAGE_EPOCH}); {_STORAGE_HINT}"
        )


def login(repo, data, provider, account):
    executable, env = _private_zeta(repo, data)
    args = [str(executable), "login", ACCOUNT_PROVIDERS[provider]]
    if account is not None:
        args += ["--account=" + account]
    return subprocess.run(args, check=False, cwd=env["HOME"], env=env).returncode


def engine(program_arguments):
    """The zeta executable of an agent-zeta job's ProgramArguments.

    A job runs zeta through the mcp.env loader (`... -- zeta serve ...`); a job
    written before NM-260 M2 runs zeta directly.
    """
    if "--" in program_arguments:
        return program_arguments[program_arguments.index("--") + 1]
    return program_arguments[0]


def _loader(repo, data):
    return [
        str(repo / ".venv/bin/python"),
        "-I",
        "-m",
        "nm_platform.mcp_env",
        str(mcp_env_path(data)),
        "--",
    ]


def mcp_secret(data, name, value):
    """Set one engine MCP secret; it applies when the engine restarts."""
    agent = data / "agent"
    if not agent.exists():
        raise ValueError("the agent is not provisioned; run bin/nm up agent first")
    private(agent)
    mcp_env.write(mcp_env_path(data), name, value)


def github_token(data, value):
    """Check and save the hosted GitHub token (GET-only checks first); it
    applies at the next bin/nm up agent."""
    agent = data / "agent"
    if not agent.exists():
        raise ValueError("the agent is not provisioned; run bin/nm up agent first")
    private(agent)
    hosted_github.save(private(github_dir(data)), value)


def relay_enroll(repo, data, machine, gateway):
    """Enroll the private zeta home in relay at the gateway origin.

    zeta reads the one-use token from a hidden prompt or one stdin line and
    writes only $ZETA_HOME/secrets/relay.json (0600); the token is never an
    argument and is never printed.
    """
    executable, env = _private_zeta(repo, data)
    args = [str(executable), "relay", "enroll", "--server", gateway]
    args += ["--machine", machine]
    return subprocess.run(args, check=False, cwd=env["HOME"], env=env).returncode


MEMORY_PROFILE = "messaging"
# zeta kinds that the messaging profile removes, mapped to the kept kinds.
_PROFILE_KINDS = [
    "--map-kind=brief=people",
    "--map-kind=decisions=preferences",
    "--map-kind=state=threads",
    "--map-kind=backlog=commitments",
    "--resolve-kind=changelog",
]


def memory_profile(repo, data, engine_state):
    """Switch the hosted project's memory to the messaging profile once.

    The engine must be stopped (`engine_state` is the agent-zeta launchd
    state, None when not loaded) so no updater writes during the switch.
    """
    if engine_state is not None:
        raise ValueError(
            f"{NAME} is {engine_state}; stop it first with bin/nm down agent"
        )
    executable, env = _private_zeta(repo, data)

    def zeta(*args):
        try:
            result = subprocess.run(
                [str(executable), "project", *args],
                check=False,
                cwd=env["HOME"],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            raise ValueError(f"zeta project {args[0]} timed out after 60 s") from None
        if result.returncode:
            raise ValueError(f"zeta project {args[0]} failed: {result.stderr.strip()}")
        return json.loads(result.stdout)

    workspace = str(workspace_path(data))
    project = zeta("discover", workspace)["project_id"]
    try:
        profile = zeta("memory", project, "--json")["schema"]["profile"]
    except KeyError, TypeError:
        raise ValueError(
            "hosted project memory is in format 1 (no schema); "
            "migrate it to entry memory first"
        ) from None
    if profile == MEMORY_PROFILE:
        print(f"agent memory profile: already {MEMORY_PROFILE}")
        return 0
    zeta("memory", project, "schema", "set-profile", MEMORY_PROFILE, *_PROFILE_KINDS)
    print(f"agent memory profile: switched to {MEMORY_PROFILE}")
    return 0


def _private_zeta(repo, data):
    """The verified pinned executable and the private environment it runs in."""
    release = _pinned_release(repo)
    root = release.parent
    current = repo / ".cache/zeta"
    executable = release / ".venv/bin/zeta"
    if (
        root.resolve() != root
        or release.is_symlink()
        or not current.is_symlink()
        or current.resolve() != release
        or executable.resolve() != executable
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise ValueError("pinned zeta is not provisioned; run bin/nm up agent first")
    _verify_release(release, release.name)
    env = zeta_environment(data)
    _check_storage(repo, Path(env["ZETA_HOME"]))
    for name in ("ZETA_HOME", "ZETA_ACCOUNT_HOME", "HOME"):
        private(Path(env[name]))
    return executable, env


def launch(executable, data, provider, model):
    socket = socket_path(data)
    if len(os.fsencode(socket)) >= 104:
        raise ValueError("NM_DATA_DIR is too long for the agent Unix socket")
    env = zeta_environment(data)
    cwd = workspace_path(data)
    args = [
        str(executable),
        "serve",
        "--socket",
        str(socket),
        "--cwd",
        str(cwd),
        "--provider",
        provider,
    ]
    if model:
        args += ["--model", model]
    return args, env


def prepare_state(args, env, settings, replace):
    """Write the managed home files; ((mcp.json), (AGENTS.md)) as
    (before, written) pairs.

    mcp.json and AGENTS.md are each read and written under zeta's own lock for
    that file, so a failed activation can restore only its own write (restore).
    """
    for path in [
        args[3],
        args[5],
        env["ZETA_HOME"],
        env["ZETA_ACCOUNT_HOME"],
        env["HOME"],
    ]:
        path = Path(path)
        private(path.parent if path == Path(args[3]) else path)
    home = Path(env["ZETA_HOME"])
    with _zeta_lock(home, MCP_LOCK):
        mcp = _merge_mcp(home / MCP_FILE, settings["nm_mcp_server"], replace)
    try:
        with _zeta_lock(home, INSTRUCTIONS_LOCK):
            instructions = _merge_instructions(
                home / INSTRUCTIONS_FILE, settings[INSTRUCTIONS_FILE], replace
            )
    except OSError, ValueError:
        restore(home, MCP_FILE, MCP_LOCK, mcp, replace)
        raise
    written = (mcp, instructions)
    try:
        profiles = home / "agents"
        if profiles.is_symlink():
            raise ValueError("zeta agent profiles must not be a symlink")
        profiles.mkdir(mode=0o700, exist_ok=True)
        for name in CONFIG_FILES:
            replace(home / name, settings[name].encode())
    except OSError, ValueError:
        restore_written(home, written, replace)
        raise
    return written


def restore_written(home, written, replace):
    mcp, instructions = written
    restore(home, MCP_FILE, MCP_LOCK, mcp, replace)
    restore(home, INSTRUCTIONS_FILE, INSTRUCTIONS_LOCK, instructions, replace)


def restore(home, name, lock, pair, replace):
    """Put back a merged file as it was, unless someone wrote it after
    provisioning (zeta's tools view, or an approved prompt change)."""
    before, written = pair
    path = home / name
    try:
        with _zeta_lock(home, lock):
            current = path.read_bytes() if path.exists() else None
            if current != written:
                print(f"agent: kept {name}, changed after provisioning wrote it")
            elif before is None:
                path.unlink()
            else:
                replace(path, before)
    except ValueError:
        print(f"agent: kept {name}, zeta was writing it")


# zeta takes these exclusive flocks for every write of mcp.json (MCP
# management) and of AGENTS.md (home instructions).
MCP_LOCK = f".{MCP_FILE}.lock"
INSTRUCTIONS_LOCK = ".home-instruction.lock"
LOCK_SECONDS = 5


@contextmanager
def _zeta_lock(home, lock):
    with (home / lock).open("a+") as handle:
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError(f"zeta {lock[1:-5]} is busy; retry") from None
                time.sleep(0.01)
        yield


def _merge_instructions(path, base, replace):
    """Write the new base with the live learned part byte-exact; (before, written).

    A file without the sentinel (zeta's seeded identity, or a release before
    the learned part) has no learned part. A malformed or tampered learned
    part refuses: it is never dropped silently, and never kept unchecked.
    """
    current = path.read_bytes() if path.exists() else None
    learned = ""
    if current is not None:
        try:
            text = current.decode("utf-8")
            if OVERLAY_SENTINEL in text:
                learned = split_overlay(text)[1]
                check_learned(learned)
        except (UnicodeDecodeError, OverlayError) as exc:
            reason = (
                str(exc) if isinstance(exc, OverlayError) else "the file is not UTF-8"
            )
            raise ValueError(
                f"$NM_DATA_DIR/agent/zeta/AGENTS.md: {reason}. fix or remove the "
                f"learned part below the line {OVERLAY_SENTINEL} by hand, then "
                "rerun bin/nm up agent"
            ) from None
    written = compose_overlay(base, learned).encode()
    replace(path, written)
    return current, written


def _merge_mcp(path, server, replace):
    # Replace only the reserved `nm` server; every other key stays as written.
    try:
        current = path.read_bytes()
    except FileNotFoundError:
        current = None
        document = {}
    else:
        try:
            document = json.loads(current)
        except ValueError, RecursionError:
            document = None
        if type(document) is not dict or type(document.get("servers", {})) is not dict:
            raise ValueError(
                f"{path} is not a valid MCP config object; fix it, then run bin/nm up agent"
            )
    document["servers"] = {**document.get("servers", {}), "nm": server}
    written = (json.dumps(document, indent=2) + "\n").encode()
    replace(path, written)
    return current, written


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
    release = _pinned_release(repo)
    pin = release.name
    root = release.parent
    if root.resolve() != root:
        raise ValueError("invalid zeta release directory")
    root.mkdir(parents=True, exist_ok=True)
    current = repo / ".cache/zeta"
    if current.exists() or current.is_symlink():
        if not current.is_symlink() or current.resolve().parent != root:
            raise ValueError("invalid .cache/zeta checkout link")
        _clean(current.resolve())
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
            if _service(repo, "probe", str(path), timeout=remaining):
                return
            break
        time.sleep(min(0.1, remaining))
    raise ValueError("zeta failed private hello or policy checks")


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
    _check_storage(repo, Path(zeta_environment(data)["ZETA_HOME"]))
    path, state = inspected
    previous = path.read_bytes() if path.exists() else None
    installed = None
    if previous:
        installed = Path(engine(plistlib.loads(previous)["ProgramArguments"])).parents[
            2
        ]
    release, current, executable = install(
        repo, uv, installed if state is not None else None
    )
    provider = os.environ.get("NM_AGENT_PROVIDER", "codex")
    model = os.environ.get("NM_AGENT_MODEL", "")
    if provider not in ACCOUNT_PROVIDERS:
        raise ValueError("NM_AGENT_PROVIDER must be codex or claude")
    settings = _service(repo, "settings", str(port), timeout=20)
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
    if any(
        (home / p).is_symlink() for p in (*CONFIG_FILES, INSTRUCTIONS_FILE, MCP_FILE)
    ):
        raise ValueError("zeta config files must not be symlinks")
    files = [home / name for name in CONFIG_FILES]
    saved = {p: p.read_bytes() if p.exists() else None for p in files}
    written = None
    try:
        # A shared or malformed secret file fails here, not in a restart loop.
        mcp_env.read(mcp_env_path(data))
        hosted_github.provision(private(github_dir(data)), repo / ".venv/bin/python")
        written = prepare_state(args, env, settings, replace)
        content = agent_plist(NAME, [*_loader(repo, data), *args], repo, logs, env)
        jobs.up(NAME, path, state, content)
        ready(repo, Path(args[3]))
    except OSError, ValueError, subprocess.SubprocessError:
        for p, contents in saved.items():
            if contents is None:
                p.unlink(missing_ok=True)
            else:
                replace(p, contents)
        if written is not None:
            restore_written(home, written, replace)
        failed_state = jobs.inspect(NAME)[1]
        # A previous release may not support this home's writer epoch.
        if (
            previous
            and state is not None
            and engine(plistlib.loads(previous)["ProgramArguments"]) == str(executable)
        ):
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
