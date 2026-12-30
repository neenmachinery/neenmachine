"""The agent engine's private MCP secret file, `$NM_DATA_DIR/agent/mcp.env`.

One `NAME=value` per line; blank lines and `#` comments are skipped. The file
is owner-only (0600) and is read only by the engine launcher, which adds the
values to zeta's environment so MCP definitions can name them as `${NAME}`.
Errors name the line or the variable, never a value.

Run as `python -I -m nm_platform.mcp_env <file> -- <program> [args...]`: it
loads the file and replaces itself with the program.
"""

import os
import re
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from nm_core.agent import MCP_ENV_NAME, ZETA_UNSET

MAX_BYTES = 64 * 1024
MAX_VALUE = 8192
# The engine's own environment and loader variables stay the launcher's, and
# git and gh keep only the hosted token (NM-300): no git, gh, GitHub token, or
# ssh-agent variable may come from this file.
RESERVED = {
    "HOME",
    "PATH",
    "TMPDIR",
    "SHELL",
    "USER",
    "LOGNAME",
    "GITHUB_TOKEN",
    *ZETA_UNSET,
}
RESERVED_PREFIXES = ("ZETA_", "NM_", "DYLD_", "LD_", "PYTHON", "GIT_", "GH_")


def check_name(name):
    if not re.fullmatch(MCP_ENV_NAME, name):
        raise ValueError(
            "secret names use A-Z, 0-9 and _, start with a letter, and have at most 128 characters"
        )
    if name in RESERVED or name.startswith(RESERVED_PREFIXES):
        raise ValueError(f"{name} is reserved for the engine environment")


def _check_value(name, value):
    if not value or len(value) > MAX_VALUE or any(c in value for c in "\r\n\0"):
        raise ValueError(
            f"the value of {name} must be one line of 1 to {MAX_VALUE} characters"
        )


def read(path):
    """The file's variables; {} when it does not exist. Refuses a shared file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    except OSError:
        raise ValueError(f"cannot safely open {path}") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError(f"{path} must be a regular file owned by this user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError(f"{path} must be owner-only; run chmod 600 {path}")
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError(f"{path} is larger than {MAX_BYTES} bytes")
    try:
        text = raw.decode()
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not UTF-8") from None
    values = {}
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        try:
            if not sep:
                raise ValueError("expected NAME=value")
            check_name(name)
            _check_value(name, value)
            if name in values:
                raise ValueError(f"{name} appears twice")
        except ValueError as exc:
            raise ValueError(f"{path} line {number}: {exc}") from None
        values[name] = value
    return values


def write(path, name, value):
    """Set or replace one variable; the file stays owner-only."""
    check_name(name)
    _check_value(name, value)
    values = read(path) | {name: value}
    body = "".join(f"{key}={item}\n" for key, item in values.items())
    # NamedTemporaryFile creates the file 0600; rename keeps that mode.
    with NamedTemporaryFile(dir=path.parent, prefix=".mcp.env.", delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(body.encode())
            file.flush()
            os.fsync(file.fileno())
            file.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def main(argv):
    if len(argv) < 3 or argv[1] != "--":
        print("usage: mcp_env <file> -- <program> [args...]", file=sys.stderr)
        return 2
    try:
        values = read(Path(argv[0]))
    except ValueError as exc:
        print(f"agent-zeta: {exc}", file=sys.stderr)
        return 2
    program = argv[2]
    inherited = {k: v for k, v in os.environ.items() if k not in ZETA_UNSET}
    os.execve(program, [program, *argv[3:]], inherited | values)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
