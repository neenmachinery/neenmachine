"""Process configuration from the environment and the local gitignored .env."""

import os
import re
from collections.abc import Mapping, MutableMapping
from pathlib import Path

_ASSIGNMENT = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)")
_VALUE = re.compile(r"""(?:'([^']*)'|"([^"]*)")\s*(?:#.*)?""")


def load_env(
    repo_root: Path, *, environ: MutableMapping[str, str] | None = None
) -> None:
    """Fill unset keys in the supplied or process environment from its .env."""
    if environ is None:
        environ = os.environ
    home = environ.get("NM_HOME")
    path = (Path(home).expanduser() if home else repo_root) / ".env"
    for name, value in read_env(path).items():
        environ.setdefault(name, value)


def read_env(path: Path) -> dict[str, str]:
    """Read .env assignments without changing the process environment.

    Missing files are fine. Accept KEY=value (optional export), literal single-
    or double-quoted values, and comments. No escapes, expansion or multiline values.
    Invalid lines raise ValueError without showing their contents.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    except UnicodeError:
        raise ValueError(".env must be UTF-8") from None

    values = {}
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ASSIGNMENT.fullmatch(line)
        if match is None:
            raise ValueError(f"invalid .env assignment on line {number}")
        name, value = match.groups()
        if value.startswith(("'", '"')):
            quoted = _VALUE.fullmatch(value)
            if quoted is None:
                raise ValueError(f"invalid .env quoted value on line {number}")
            value = quoted[1] if quoted[1] is not None else quoted[2]
        else:
            value = re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].rstrip()
        if "\x00" in value:
            raise ValueError(f"invalid .env value on line {number}")
        values[name] = value

    return values


def require_secret(name: str) -> str:
    """Return the secret or raise KeyError containing only its name if unset or empty."""
    value = os.environ.get(name)
    if not value:
        raise KeyError(name)
    return value


# The one checkout that owns live state (launchd jobs, Caddy admin, Serve, and the
# ~/.neenmachine data and logs), relative to the user's home.
DEPLOY = Path("fun/machine/.worktrees/deploy")
# This checkout: the workspace installs core editable from <checkout>/core/src.
CHECKOUT = Path(__file__).resolve().parents[3]


def is_deploy_checkout(checkout: Path) -> bool:
    return checkout == (Path.home() / DEPLOY).resolve()


def _state_dir(variable: str, name: str, environ: Mapping[str, str]) -> Path:
    value = environ.get(variable)
    if value:
        return Path(value).expanduser()
    # Only deploy defaults to the live state; other checkouts keep their own.
    root = Path("~/.neenmachine") if is_deploy_checkout(CHECKOUT) else CHECKOUT / ".nm"
    return root.expanduser() / name


def data_dir(*, environ: Mapping[str, str] = os.environ) -> Path:
    """Return NM_DATA_DIR, or the checkout's default data dir when unset or empty."""
    return _state_dir("NM_DATA_DIR", "data", environ)


def log_dir(*, environ: Mapping[str, str] = os.environ) -> Path:
    """Return NM_LOG_DIR, or the checkout's default log dir when unset or empty."""
    return _state_dir("NM_LOG_DIR", "logs", environ)
