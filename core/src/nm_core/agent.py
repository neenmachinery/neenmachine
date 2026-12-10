"""Native agent configuration shared by the platform and service."""

import os

APPROVALS_ENV = "NM_AGENT_APPROVALS"
ACCOUNT_PROVIDERS = {"claude": "anthropic", "codex": "codex"}


def approval_mode():
    mode = os.environ.get(APPROVALS_ENV, "auto")
    if mode not in ("auto", "ask"):
        raise ValueError(f"{APPROVALS_ENV} must be auto or ask")
    return mode


def socket_path(data):
    return data / "agent" / "s" / "z"


DAILY_LIMITS = {
    "NM_AGENT_DAILY_REQUEST_LIMIT": 200,
    "NM_AGENT_DAILY_TOKEN_LIMIT": 1_000_000,
}
