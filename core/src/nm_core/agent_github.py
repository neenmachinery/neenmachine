"""The hosted agent's GitHub token: the one owner of where it lives and how it
is read and written (NM-300).

Callers (the setter, the git credential helper, the gh wrapper, the code-flow
gate, status, and doctor) use only `present`, `inspect`, `read`, `identity`,
and `save`, and never learn how the token got there. The token is never
logged; errors and results carry states, never the value or the path content.

`$NM_DATA_DIR/agent/github/` (0700) holds `token` (0600) and the non-secret
`identity.json` (login and numeric id, for the commit author).
"""

import json
import os
import re
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

_TOKEN = "token"
_IDENTITY = "identity.json"
# Any GitHub token shape; the setter decides which kinds it accepts.
_TOKEN_TEXT = re.compile(r"[A-Za-z0-9_]{20,255}")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")


def directory(data) -> Path:
    """The owner-only directory of the token; provisioning keeps the hosted
    git and gh files beside it."""
    return Path(data) / "agent" / "github"


def token_path(data) -> Path:
    return directory(data) / _TOKEN


def ensure_directory(data) -> Path:
    """Create the directory owner-only (0700) or refuse one that is not."""
    path = directory(data)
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


def inspect(data) -> list[str] | None:
    """None when there is no token; else the problems by name (empty when the
    token is an owner-only regular file in an owner-only directory)."""
    try:
        info = token_path(data).lstat()
        folder = directory(data).lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return ["could not check the token file"]
    problems = []
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        problems.append("not a regular file of this user")
    elif stat.S_IMODE(info.st_mode) & 0o077:
        problems.append(f"unsafe mode {stat.S_IMODE(info.st_mode):04o}, expected 0600")
    if (
        not stat.S_ISDIR(folder.st_mode)
        or folder.st_uid != os.getuid()
        or stat.S_IMODE(folder.st_mode) != 0o700
    ):
        problems.append("its directory is not owner-only (0700)")
    return problems


def present(data) -> bool:
    """True when the token file passes `inspect` (presence only, never read):
    the gate, status, doctor, and the helper apply one rule."""
    return inspect(data) == []


def read(data) -> str | None:
    """The token, or None when it is missing, unsafe (`present` is false), or
    malformed."""
    if not present(data):
        return None
    try:
        fd = os.open(token_path(data), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
    return token if _TOKEN_TEXT.fullmatch(token) else None


def identity(data) -> tuple[str, int] | None:
    """(login, id) of the token's account, or None."""
    try:
        value = json.loads((directory(data) / _IDENTITY).read_text())
    except OSError, ValueError:
        return None
    login = value.get("login") if isinstance(value, dict) else None
    number = value.get("id") if isinstance(value, dict) else None
    if (
        isinstance(login, str)
        and _LOGIN.fullmatch(login)
        and type(number) is int
        and number > 0
    ):
        return login, number
    return None


def replace_file(path: Path, content: bytes, mode: int = 0o600) -> None:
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


def save(data, token: str, login: str, number: int) -> None:
    """Replace the token, then its identity (both 0600, atomic)."""
    if not _TOKEN_TEXT.fullmatch(token):
        raise ValueError("the token is malformed")
    if not _LOGIN.fullmatch(login) or type(number) is not int or number <= 0:
        raise ValueError("the GitHub identity is malformed")
    folder = ensure_directory(data)
    replace_file(folder / _TOKEN, token.encode())
    replace_file(
        folder / _IDENTITY, json.dumps({"login": login, "id": number}).encode()
    )
