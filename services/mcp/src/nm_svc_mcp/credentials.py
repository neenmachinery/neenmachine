"""The one place the gateway reads an upstream credential.

Every credentialed server takes its token from the accounts broker (NM-305) as
client `mcp-gateway`, purpose `write`, naming its account so several connected
accounts never make the broker answer `ambiguous_account`. Nothing here logs,
prints, or puts a credential or an account label in an exception.
"""

from nm_core import accounts

from .servers import Server

CLIENT = "mcp-gateway"
PURPOSE = "write"


class CredentialUnavailable(Exception):
    """The server's credential is missing; the message never holds a value."""


def token(server: Server) -> str:
    """The credential value of a credentialed server (blocking; call in a thread)."""
    credential = server.credential
    if credential is None or server.account is None:
        raise CredentialUnavailable(server.name)
    try:
        value = accounts.token(
            CLIENT, credential.provider, PURPOSE, account=server.account
        ).access_token
    except accounts.AccountsError:
        raise CredentialUnavailable(server.name) from None
    if not value or not value.isprintable() or not value.isascii():
        raise CredentialUnavailable(server.name)
    return value


def forget(server: Server) -> None:
    """Drop the cached broker token of a credentialed server after an upstream 401."""
    if server.credential is not None:
        accounts.forget(CLIENT, server.credential.provider)


def connections() -> list[dict] | None:
    """The broker's connected accounts (metadata only), or None when unreadable."""
    try:
        listed = accounts.connections(CLIENT)["connections"]
        return [
            {
                "id": c["id"],
                "provider": c["provider"],
                "account": c["account"],
                "status": c["status"],
            }
            for c in listed
            if all(
                isinstance(c.get(k), str)
                for k in ("id", "provider", "account", "status")
            )
        ]
    except accounts.AccountsError, KeyError, TypeError, AttributeError:
        return None
