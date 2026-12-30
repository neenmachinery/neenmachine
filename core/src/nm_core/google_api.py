"""One small Google REST client shared by accounts (OAuth, Calendar channels) and
activity (Gmail and Calendar reads) (NM-305 S13).

`send` is the only place that touches the network: tests replace it with a
stand-in. A call returns the status and the decoded JSON object (an empty dict
for an empty or non-JSON body); it never logs, and an error never carries a
token, a request body, or a response body.
"""

from __future__ import annotations

import json
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit

from .errors import SafeError

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CALENDAR = "https://www.googleapis.com/calendar/v3"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
TIMEOUT = 20.0
RESPONSE_BYTES = 16 * 1024 * 1024


class GoogleUnavailable(SafeError):
    """Google could not be reached, or answered with something that is not JSON."""

    def __init__(self) -> None:
        super().__init__("google unavailable")


def send(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    """One HTTPS request; the raw status and body (bounded)."""
    parts = urlsplit(url)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    connection_type = HTTPSConnection if parts.scheme == "https" else HTTPConnection
    conn = connection_type(parts.netloc, timeout=TIMEOUT)
    try:
        conn.request(method, target, body, headers)
        with conn.getresponse() as response:
            return response.status, response.read(RESPONSE_BYTES + 1)
    except OSError, HTTPException:
        raise GoogleUnavailable() from None
    finally:
        conn.close()


def call(
    method: str,
    url: str,
    *,
    token: str | None = None,
    query: dict | list | None = None,
    form: dict | None = None,
    json_body: dict | None = None,
) -> tuple[int, dict]:
    """One call: bearer `token`, `query` parameters, a form or JSON body."""
    headers = {"Accept": "application/json"}
    body = None
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if form is not None:
        body = urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        body = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    if body is not None or method == "POST":
        headers["Content-Length"] = str(len(body or b""))
    if query:
        url = f"{url}?{urlencode(query, doseq=True)}"
    status, raw = send(method, url, headers, body)
    if len(raw) > RESPONSE_BYTES:
        raise GoogleUnavailable()
    if not raw.strip():
        return status, {}
    try:
        payload = json.loads(raw)
    except ValueError, RecursionError:
        if status >= 400:
            return status, {}
        raise GoogleUnavailable() from None
    return status, payload if isinstance(payload, dict) else {}


def error_reason(payload: dict) -> str:
    """A short safe code from a Google error body (`error` or the first reason)."""
    error = payload.get("error")
    reason = None
    if isinstance(error, str):
        reason = error
    elif isinstance(error, dict):
        details = error.get("errors")
        if isinstance(details, list) and details and isinstance(details[0], dict):
            reason = details[0].get("reason")
        reason = reason or error.get("status")
    if not isinstance(reason, str):
        return "error"
    cleaned = "".join(c for c in reason if c.isalnum() or c in "._-")[:64]
    return cleaned or "error"


def calendar_ids(token: str) -> list[str] | None:
    """Every calendar on the account's calendar list; None when Google refuses."""
    ids: list[str] = []
    page: str | None = None
    while True:
        query = {"maxResults": 250, "fields": "items(id,deleted),nextPageToken"}
        if page:
            query["pageToken"] = page
        status, payload = call(
            "GET", f"{CALENDAR}/users/me/calendarList", token=token, query=query
        )
        if status != 200:
            return None
        for item in payload.get("items") or []:
            valid = isinstance(item, dict) and isinstance(item.get("id"), str)
            if valid and not item.get("deleted"):
                ids.append(item["id"])
        page = payload.get("nextPageToken")
        if not isinstance(page, str) or not page:
            return ids
