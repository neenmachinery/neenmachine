"""The deploy-side accounts commands: `bin/nm accounts-import` and doctor's accounts check.

Both talk to the accounts broker socket only. The import reads the secret from a
hidden prompt or exactly one stdin line, never argv, and never prints it; doctor
prints names, states, and counts, never values.
"""

from __future__ import annotations

import getpass
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from nm_core import accounts

# `bin/nm accounts-import <kind>` -> the broker's (provider, credential kind).
KINDS = {
    "github": ("github", "classic"),
    "linear": ("linear", "api_key"),
    "slack-config": ("slack", "config_refresh"),
}

_PROMPTS = {
    "github": "GitHub personal access token (hidden): ",
    "linear": "Linear API key (hidden): ",
    "slack-config": "Slack configuration refresh token, xoxe-... (hidden): ",
}
_REFUSALS = {
    "invalid_shape": "the value is not a {label} (wrong shape); nothing was stored",
    "rejected": "{provider} rejected the value; nothing was stored",
    "verify_failed": "could not verify the value with {provider}; nothing was stored, try again",
    "missing_scopes": (
        "the token lacks a needed scope (it needs repo, workflow, admin:org_hook, "
        "and admin:repo_hook); nothing was stored"
    ),
    "unavailable": (
        "the accounts broker is not running or its key is unavailable "
        "(Keychain locked); run bin/nm up accounts and try again"
    ),
}
_NAMES = {"github": "GitHub", "linear": "Linear", "slack": "Slack"}
_LABELS = {
    "github": "GitHub personal access token (ghp_..., gho_..., or github_pat_...)",
    "linear": "Linear API key (lin_api_...)",
    "slack-config": "Slack configuration refresh token (xoxe-...)",
}


def read_value(kind: str, stdin: TextIO | None = None) -> str:
    stdin = sys.stdin if stdin is None else stdin
    if stdin.isatty():
        return getpass.getpass(_PROMPTS[kind])
    return stdin.readline().removesuffix("\n").removesuffix("\r")


def run_import(
    kind: str,
    *,
    read: Callable[[str], str] = read_value,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    provider, credential = KINDS[kind]
    value = read(kind).strip()
    if not value:
        print("nm: accounts-import: no value read; nothing was stored", file=err)
        return 1
    try:
        result = accounts.import_secret(provider, credential, value)
    except accounts.AccountsError as exc:
        text = _REFUSALS.get(exc.code, "the broker refused the import ({code})")
        print(
            "nm: accounts-import: "
            + text.format(
                label=_LABELS[kind], provider=_NAMES[provider], code=exc.code
            ),
            file=err,
        )
        return 1
    if provider == "slack":
        print(
            f"accounts: slack app for workspace {result.get('account')} is "
            f"{str(result.get('status')).replace('_', ' ')}; open /accounts and press connect",
            file=out,
        )
        return 0
    print(
        f"accounts: {provider} connected as {result.get('account')} "
        f"(status {result.get('status')})",
        file=out,
    )
    return 0


def doctor_checks(data: Path) -> list[tuple[str, bool, str, str]]:
    """Names-only checks: key state and connection counts by status."""
    try:
        payload = accounts.connections(
            "accounts-cli", at=data / "accounts" / accounts.SOCKET_NAME
        )
        key = payload["key"]
        statuses = Counter(item["status"] for item in payload["connections"])
        github = Counter(
            item["status"]
            for item in payload["connections"]
            if item["provider"] == "github"
        )
    except accounts.AccountsError, KeyError, TypeError:
        return [("accounts broker", False, "", "unreachable; run bin/nm up accounts")]
    counts = ", ".join(f"{n} {status}" for status, n in sorted(statuses.items()))
    return [
        ("accounts broker", True, "reachable", ""),
        (
            "accounts key",
            key == "ok",
            "present",
            "unavailable (Keychain locked?); unlock it and run bin/nm up accounts",
        ),
        ("accounts connections", True, counts or "none", ""),
        # Informational when missing: GitHub activity and code proposals stay off.
        (
            "accounts github",
            github["connected"] <= 1,
            "connected"
            if github["connected"]
            else "not connected (informational; run bin/nm accounts-import github)",
            "several connected; disconnect all but one in /accounts",
        ),
    ]
