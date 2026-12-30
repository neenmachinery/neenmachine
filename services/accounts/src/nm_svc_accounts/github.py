"""GitHub personal tokens: shape check, one GET /user over https, and the REST
client the hook reconcile uses (`Api`).

The connection is the operator's own account. Its login and numeric id (the commit
author of the hosted agent) and the scopes GitHub reports in `X-OAuth-Scopes` are
metadata; the token is never logged, returned, or put in an error.
"""

from __future__ import annotations

import json
import re
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from .errors import ImportRefused

# The secret kind the connection's token is sealed as.
KIND = "classic"
# Classic (ghp_), OAuth (gho_), and fine-grained (github_pat_) personal tokens.
SHAPE = re.compile(r"gh[po]_[A-Za-z0-9]{20,251}|github_pat_[A-Za-z0-9_]{20,240}")
# The scopes webhook setup and the agent's pushes need (design 6.2); a token that
# reports scopes must hold each one. Fine-grained tokens report none.
REQUIRED = ("repo", "workflow", "admin:org_hook", "admin:repo_hook")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_RESPONSE_BYTES = 256 * 1024
_API_HOST = "api.github.com"
_API_RESPONSE_BYTES = 8 * 1024 * 1024
_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')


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


class ApiError(Exception):
    """A GitHub REST call that did not succeed; `status` is 0 for a network error.
    Carries no body text, URL, or token."""

    def __init__(self, status: int, sso: bool = False) -> None:
        super().__init__(f"GitHub API error {status}")
        self.status = status
        self.sso = sso  # a 403 because the org enforces SAML SSO for the token


class Api:
    """GitHub REST as the connection's account. The token stays in this object."""

    def __init__(self, token: str) -> None:
        self._token = token

    def __repr__(self) -> str:
        return "Api(<redacted>)"

    def call(self, method: str, path: str, body: dict | None = None):
        """One request; (payload, next page path or None). Raises ApiError."""
        conn = HTTPSConnection(_API_HOST, timeout=15)
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "neenmachine-accounts",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, data, headers)
            with conn.getresponse() as response:
                status = response.status
                raw = response.read(_API_RESPONSE_BYTES + 1)
                link = response.getheader("Link") or ""
                sso = response.getheader("X-GitHub-SSO") is not None
        except OSError, HTTPException:
            raise ApiError(0) from None
        finally:
            conn.close()
        if not 200 <= status < 300 or len(raw) > _API_RESPONSE_BYTES:
            raise ApiError(status, sso=status == 403 and sso)
        try:
            payload = json.loads(raw) if raw else None
        except ValueError, RecursionError:
            raise ApiError(status) from None
        return payload, _next_path(link)

    def list_all(self, path: str, *, pages: int = 10) -> tuple[list, bool]:
        """The items of a paginated list, following `rel="next"` for at most `pages`
        pages, and whether that was every page."""
        items: list = []
        for _ in range(pages):
            payload, path = self.call("GET", path)
            if not isinstance(payload, list):
                raise ApiError(200)
            items += payload
            if path is None:
                return items, True
        return items, False


def _next_path(link: str) -> str | None:
    """The path and query of the next page, only on the API host."""
    match = _NEXT.search(link)
    if match is None:
        return None
    url = urlsplit(match[1])
    if url.scheme != "https" or url.hostname != _API_HOST:
        return None
    return url.path + (f"?{url.query}" if url.query else "")
