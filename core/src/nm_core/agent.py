"""Native agent configuration shared by the platform and service."""

ACCOUNT_PROVIDERS = {"claude": "anthropic", "codex": "codex"}


def socket_path(data):
    return data / "agent" / "s" / "z"
