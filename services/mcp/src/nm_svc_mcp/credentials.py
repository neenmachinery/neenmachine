"""The one place the gateway reads an upstream credential.

Today each credentialed server names one environment value, declared in
`service.toml` `secrets`. When the accounts broker serves a provider, this body
becomes the broker call for that server and its env name is deleted.
"""

import os

from .servers import Server


class CredentialUnavailable(Exception):
    """The server's credential is missing; the message never holds a value."""


def token(server: Server) -> tuple[str, float | None]:
    """(value, expires_at or None) for a credentialed server."""
    if server.credential is None:
        raise CredentialUnavailable(server.name)
    value = os.environ.get(server.credential.env, "").strip()
    if not value or not value.isprintable() or not value.isascii():
        raise CredentialUnavailable(server.name)
    return value, None
