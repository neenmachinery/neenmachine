"""The hosted agent's own GitHub credential (NM-300).

`bin/nm agent-github-token` checks one fine-grained token with GET-only calls
and saves it, with its non-secret identity, in the owner-only
`$NM_DATA_DIR/agent/github/`. Provisioning (`bin/nm up agent`) writes the
hosted git and gh configuration next to it. Nothing puts the token in an
environment variable of the engine, a config file, a prompt, or a log: two
small programs read the file only when git or gh needs it.

- `git-credential-nm`: the only git credential helper of the hosted engine
  (`zeta_environment` turns off the system config and resets every other
  helper). It answers `get` for exactly https://github.com/<CODE_REPO>(.git)
  and nothing for any other host or path.
- `gh`: earlier in the hosted PATH than the real gh. It sets GH_TOKEN in the
  real gh's process only and refuses `gh auth`, which could print the token.

Run the two as `python -I -m nm_platform.hosted_github {credential,gh} <dir> ...`.
"""

import http.client
import json
import os
import re
import shlex
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from nm_core.agent import CODE_REPO, GITHUB_BIN, GITHUB_GH_CONFIG, GITHUB_GITCONFIG

TOKEN = "token"
IDENTITY = "identity.json"
# A fine-grained personal access token. Classic tokens are refused: they cannot
# be limited to one repository.
_TOKEN = re.compile(r"github_pat_[A-Za-z0-9_]{20,240}")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
API = "api.github.com"
_MAX_RESPONSE = 1024 * 1024
# gh reads a token from its config before the keychain. This placeholder makes
# a direct call of the real gh fail to authenticate instead of falling back to
# another login; the wrapper's GH_TOKEN wins over it.
PLACEHOLDER = "nm-hosted-no-token"
_ALLOWED_PATHS = {CODE_REPO, f"{CODE_REPO}.git"}
_TOKEN_ENV = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


class TokenError(ValueError):
    """A safe message: it never holds the token."""


def check_shape(token):
    if not _TOKEN.fullmatch(token):
        raise TokenError(
            "expected one fine-grained personal access token (github_pat_...)"
        )


def _get(path, token):
    """(status, JSON) of one GET to the GitHub API; never follows a redirect."""
    connection = http.client.HTTPSConnection(API, timeout=15)
    try:
        connection.request(
            "GET",
            path,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "neenmachine-agent-github-token",
            },
        )
        response = connection.getresponse()
        body = response.read(_MAX_RESPONSE + 1)
        status = response.status
    except OSError, http.client.HTTPException:
        raise TokenError("could not reach GitHub") from None
    finally:
        connection.close()
    try:
        value = json.loads(body) if len(body) <= _MAX_RESPONSE else None
    except ValueError:
        value = None
    return status, value


def validate(token):
    """The token's (login, id) when it can push to CODE_REPO. GET only."""
    check_shape(token)
    status, user = _get("/user", token)
    if status != 200 or not isinstance(user, dict):
        raise TokenError(f"GitHub refused the token (HTTP {status})")
    login, number = user.get("login"), user.get("id")
    if (
        not isinstance(login, str)
        or not _LOGIN.fullmatch(login)
        or type(number) is not int
        or number <= 0
    ):
        raise TokenError("GitHub returned an unexpected user")
    status, repo = _get(f"/repos/{CODE_REPO}", token)
    if status != 200 or not isinstance(repo, dict):
        raise TokenError(f"the token cannot read {CODE_REPO} (HTTP {status})")
    permissions = repo.get("permissions")
    if not isinstance(permissions, dict) or permissions.get("push") is not True:
        raise TokenError(f"the token cannot push to {CODE_REPO}")
    return login, number


def _replace(path, content, mode=0o600):
    # NamedTemporaryFile creates the file 0600 in the same directory.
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


def save(directory, token):
    """Validate the token, then replace the token and identity files in the
    owner-only `directory`."""
    login, number = validate(token)
    _replace(directory / IDENTITY, json.dumps({"login": login, "id": number}).encode())
    _replace(directory / TOKEN, token.encode())


def read_token(directory):
    """The saved token, or None when it is missing or not an owner-only
    regular file of this user."""
    try:
        fd = os.open(directory / TOKEN, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            return None
        raw = stream.read(512)
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    return token if _TOKEN.fullmatch(token) else None


def identity(directory):
    """(login, id) saved with the token, or None."""
    try:
        value = json.loads((directory / IDENTITY).read_text())
    except OSError, ValueError:
        return None
    login = value.get("login") if isinstance(value, dict) else None
    number = value.get("id") if isinstance(value, dict) else None
    if isinstance(login, str) and _LOGIN.fullmatch(login) and type(number) is int:
        return login, number
    return None


def gitconfig(directory):
    """The hosted global git config: the token's identity as the author, and
    no author at all (commits fail) without one."""
    text = "[user]\n\tuseConfigOnly = true\n"
    saved = identity(directory)
    if saved:
        login, number = saved
        text += (
            f"\tname = {login}\n\temail = {number}+{login}@users.noreply.github.com\n"
        )
    return text


def provision(directory, python):
    """Write the hosted git and gh files into the owner-only `directory`."""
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
            f'{mode} {shlex.quote(str(directory))} "$@"\n'
        )
        _replace(directory / GITHUB_BIN / program, launcher.encode(), 0o700)
    _replace(directory / GITHUB_GH_CONFIG / "config.yml", b'version: "1"\n')
    _replace(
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
    _replace(directory / GITHUB_GITCONFIG, gitconfig(directory).encode())


def credential(directory, operation, stream):
    """git credential helper output for one request: the token only for
    `get` on exactly https://github.com/<CODE_REPO>(.git), else nothing."""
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
    if (
        request.get("protocol") != "https"
        or request.get("host") != "github.com"
        or request.get("path") not in _ALLOWED_PATHS
    ):
        return ""
    token = read_token(directory)
    if token is None:
        return ""
    return f"username=x-access-token\npassword={token}\n"


def _real_gh(directory):
    own = (directory / GITHUB_BIN).resolve()
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or Path(entry).resolve() == own:
            continue
        candidate = Path(entry) / "gh"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def gh(directory, args):
    """Run the real gh with the saved token in its environment only."""
    if args and args[0] == "auth":
        print(
            "gh auth is not available here: the host manages this GitHub login",
            file=sys.stderr,
        )
        return 2
    token = read_token(directory)
    if token is None:
        print(
            "gh: no GitHub token is set up for the agent; the operator runs "
            "bin/nm agent-github-token",
            file=sys.stderr,
        )
        return 1
    program = _real_gh(directory)
    if program is None:
        print("gh: the GitHub CLI is not installed", file=sys.stderr)
        return 1
    env = {k: v for k, v in os.environ.items() if k not in _TOKEN_ENV}
    env.update(GH_TOKEN=token, GH_PROMPT_DISABLED="1")
    os.execve(program, [program, *args], env)


def main(argv):
    if len(argv) < 2 or argv[0] not in ("credential", "gh"):
        print("usage: hosted_github {credential,gh} <dir> ...", file=sys.stderr)
        return 2
    directory = Path(argv[1])
    if argv[0] == "gh":
        return gh(directory, argv[2:])
    operation = argv[2] if len(argv) > 2 else ""
    sys.stdout.write(credential(directory, operation, sys.stdin))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
