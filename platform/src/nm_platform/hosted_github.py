"""The hosted agent's git and gh access as the operator's GitHub account (NM-300, NM-305).

The token lives only in accounts (`bin/nm accounts-import github`). Provisioning
(`bin/nm up agent`) writes the hosted git and gh configuration into the owner-only
`$NM_DATA_DIR/agent/github/`; two small programs ask the accounts broker for the
token (client `agent`, purpose `write`) each time git or gh needs it. Nothing puts
the token in an environment variable of the engine, a config file, a prompt, or a
log.

- `git-credential-nm`: the only git credential helper of the hosted engine
  (`zeta_environment` turns off the system config and resets every other
  helper). It answers `get` for https://github.com (any repository the
  account can reach) and nothing for any other host or protocol.
- `gh`: earlier in the hosted PATH than the real gh. It sets GH_TOKEN in the
  real gh's process only and refuses `gh auth`, which could print the token.

Run the two as `python -I -m nm_platform.hosted_github {credential,gh} <data> ...`.
"""

import os
import shlex
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from nm_core import accounts
from nm_core.agent import (
    GITHUB_BIN,
    GITHUB_CLIENT,
    GITHUB_GH_CONFIG,
    GITHUB_GITCONFIG,
    github_directory,
    github_identity,
)

# gh reads a token from its config before the keychain. This placeholder makes
# a direct call of the real gh fail to authenticate instead of falling back to
# another login; the wrapper's GH_TOKEN wins over it.
PLACEHOLDER = "nm-hosted-no-token"
_TOKEN_ENV = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


def _ensure_directory(data) -> Path:
    """Create the directory owner-only (0700) or refuse one that is not."""
    path = github_directory(data)
    if not path.parent.is_dir():
        raise ValueError("the agent is not provisioned; run bin/nm up agent first")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("the agent github directory must be owner-only (0700)")
    return path


def _replace_file(path: Path, content: bytes, mode: int = 0o600) -> None:
    """Atomic replace: a temp file in the same directory, fsync, rename."""
    with NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as file:
        tmp = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            tmp.chmod(mode)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def gitconfig(identity):
    """The hosted global git config: the connected account as the author, and
    no author at all (commits fail) without one."""
    text = "[user]\n\tuseConfigOnly = true\n"
    if identity:
        login, number = identity
        text += (
            f"\tname = {login}\n\temail = {number}+{login}@users.noreply.github.com\n"
        )
    return text


def provision(data, python):
    """Write the hosted git and gh files. The commit author comes from the GitHub
    connection in accounts; without one (or without the broker) commits fail."""
    directory = _ensure_directory(data)
    for name in (GITHUB_BIN, GITHUB_GH_CONFIG):
        path = directory / name
        if path.is_symlink():
            raise ValueError("agent github files must not be symlinks")
        path.mkdir(mode=0o700, exist_ok=True)
        path.chmod(0o700)
    for program, mode in (("git-credential-nm", "credential"), ("gh", "gh")):
        launcher = (
            "#!/bin/sh\n"
            f"exec {shlex.quote(str(python))} -I -m nm_platform.hosted_github "
            f'{mode} {shlex.quote(str(data))} "$@"\n'
        )
        _replace_file(directory / GITHUB_BIN / program, launcher.encode(), 0o700)
    _replace_file(directory / GITHUB_GH_CONFIG / "config.yml", b'version: "1"\n')
    _replace_file(
        directory / GITHUB_GH_CONFIG / "hosts.yml",
        (
            "github.com:\n"
            "    users:\n"
            f"        nm-hosted:\n            oauth_token: {PLACEHOLDER}\n"
            f"    oauth_token: {PLACEHOLDER}\n"
            "    git_protocol: https\n"
            "    user: nm-hosted\n"
        ).encode(),
    )
    try:
        identity = github_identity(data)
    except accounts.Unavailable:
        identity = None
    if identity is None:
        print(
            "github author not set: no github connection in accounts;"
            " rerun bin/nm up agent after import",
            file=sys.stderr,
        )
    _replace_file(directory / GITHUB_GITCONFIG, gitconfig(identity).encode())


def _token(data):
    """The operator's GitHub token from the broker, or None (fail closed)."""
    try:
        return accounts.token(
            GITHUB_CLIENT,
            "github",
            "write",
            at=data / "accounts" / accounts.SOCKET_NAME,
        ).access_token
    except accounts.AccountsError:
        return None


def credential(data, operation, stream):
    """git credential helper output for one request: the token only for
    `get` over https to exactly github.com (any path), else nothing."""
    if operation != "get":
        return ""
    request = {}
    for line in stream:
        line = line.rstrip("\n")
        if not line:
            break
        key, sep, value = line.partition("=")
        if sep:
            request[key] = value
    if request.get("protocol") != "https" or request.get("host") != "github.com":
        return ""
    token = _token(data)
    if token is None:
        return ""
    return f"username=x-access-token\npassword={token}\n"


def _real_gh(data):
    own = (github_directory(data) / GITHUB_BIN).resolve()
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or Path(entry).resolve() == own:
            continue
        candidate = Path(entry) / "gh"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def gh(data, args):
    """Run the real gh with the broker's token in its environment only."""
    if args and args[0] == "auth":
        print(
            "gh auth is not available here: the host manages this GitHub login",
            file=sys.stderr,
        )
        return 2
    program = _real_gh(data)
    if program is None:
        print("gh: the GitHub CLI is not installed", file=sys.stderr)
        return 1
    token = _token(data)
    if token is None:
        print(
            "gh: no GitHub account is available from accounts; the operator runs "
            "bin/nm accounts-import github (and bin/nm up accounts)",
            file=sys.stderr,
        )
        return 1
    env = {k: v for k, v in os.environ.items() if k not in _TOKEN_ENV}
    env.update(GH_TOKEN=token, GH_PROMPT_DISABLED="1")
    os.execve(program, [program, *args], env)


def main(argv):
    if len(argv) < 2 or argv[0] not in ("credential", "gh"):
        print("usage: hosted_github {credential,gh} <data> ...", file=sys.stderr)
        return 2
    data = Path(argv[1])
    if argv[0] == "gh":
        return gh(data, argv[2:])
    operation = argv[2] if len(argv) > 2 else ""
    sys.stdout.write(credential(data, operation, sys.stdin))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
