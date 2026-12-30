"""GitHub personal tokens: shape check, then one GET /user over https.

The connection is the operator's own account. Its login and numeric id (the commit
author of the hosted agent) and the scopes GitHub reports in `X-OAuth-Scopes` are
metadata; the token is never logged, returned, or put in an error.
"""

from __future__ import annotations

import json
import re
from http.client import HTTPException, HTTPSConnection

from .errors import ImportRefused

# Classic (ghp_), OAuth (gho_), and fine-grained (github_pat_) personal tokens.
SHAPE = re.compile(r"gh[po]_[A-Za-z0-9]{20,251}|github_pat_[A-Za-z0-9_]{20,240}")
# The scopes webhook setup and the agent's pushes need (design 6.2); a token that
# reports scopes must hold each one. Fine-grained tokens report none.
REQUIRED = ("repo", "workflow", "admin:org_hook", "admin:repo_hook")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_RESPONSE_BYTES = 256 * 1024


def check_shape(value: str) -> None:
    if not SHAPE.fullmatch(value):
        raise ImportRefused("invalid_shape")


def identify(token: str) -> dict:
    """The account the token belongs to and its scopes; never the token or a raw body."""
    conn = HTTPSConnection("api.github.com", timeout=15)
    try:
        conn.request(
            "GET",
            "/user",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "neenmachine-accounts",
            },
        )
        with conn.getresponse() as response:
            status, body = response.status, response.read(_RESPONSE_BYTES + 1)
            header = response.getheader("X-OAuth-Scopes")
    except OSError, HTTPException:
        raise ImportRefused("verify_failed") from None
    finally:
        conn.close()
    if status in (401, 403):
        raise ImportRefused("rejected")
    try:
        if status != 200 or len(body) > _RESPONSE_BYTES:
            raise ValueError
        user = json.loads(body)
        login, number = user["login"], user["id"]
        if not isinstance(login, str) or not _LOGIN.fullmatch(login):
            raise ValueError
        if type(number) is not int or number <= 0:
            raise ValueError
    except ValueError, KeyError, TypeError, RecursionError:
        raise ImportRefused("verify_failed") from None
    scopes = sorted({s.strip() for s in (header or "").split(",") if s.strip()})
    if header is not None and any(scope not in scopes for scope in REQUIRED):
        raise ImportRefused("missing_scopes")
    return {
        "account": login,
        "account_id": str(number),
        "identity": {"login": login, "id": number},
        "scopes": scopes,
    }
