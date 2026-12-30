"""Gmail (NM-305 S13): read every connected Google account's mail changes.

Gmail push needs Cloud Pub/Sub, so the Google loop (`runner.start_google`) calls
`poll(account)` every 15 s. It resumes `users.history.list` from the stored
`historyId` (the cursor) and stores one `email_received` row per added message
(drafts excepted: every autosave adds one) and one `label_changed` row per label
change. A history id Gmail no longer has (404) or no cursor yet is a full sync:
the profile's current history id, plus the newest messages, stored by their ids,
so a repeat stores nothing twice. Bodies stay in Gmail: agents fetch them with
tools; a row carries the subject, sender, recipients, snippet, and ids.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import quote

from nm_core import accounts
from nm_core.errors import SafeError
from nm_core.google_api import GMAIL, call
from nm_core.redaction import redact_secrets

from .model import Event, utc_timestamp

SOURCE = "email"
CLIENT = "activity"
FULL_SYNC_MESSAGES = 50
HISTORY_PAGE = 500
_TEXT = 500
_METADATA = ("From", "To", "Subject")


class GmailRefused(SafeError):
    def __init__(self) -> None:
        super().__init__("gmail refused the request")


def _token(account: str) -> str:
    return accounts.token(CLIENT, "google", "read", account=account).access_token


def _get(token: str, account: str, path: str, query: dict | None = None):
    status, payload = call("GET", f"{GMAIL}{path}", token=token, query=query)
    if status == 401:
        accounts.forget(CLIENT, "google")
        raise GmailRefused()
    return status, payload


def _text(value, limit: int = _TEXT) -> str:
    return redact_secrets(value if isinstance(value, str) else "")[:limit]


def _message(token: str, account: str, message_id: str) -> Event | None:
    status, message = _get(
        token,
        account,
        f"/messages/{quote(message_id, safe='')}",
        {"format": "metadata", "metadataHeaders": list(_METADATA)},
    )
    if status == 404:
        return None  # deleted since
    if status != 200:
        raise GmailRefused()
    labels = [
        label for label in message.get("labelIds") or [] if isinstance(label, str)
    ]
    if "DRAFT" in labels:
        return None
    headers = {
        header.get("name", "").lower(): header.get("value")
        for header in (message.get("payload") or {}).get("headers") or []
        if isinstance(header, dict)
    }
    subject = _text(headers.get("subject"), 300) or "(no subject)"
    sender = _text(headers.get("from"), 300)
    try:
        received = datetime.fromtimestamp(int(message["internalDate"]) / 1000, UTC)
    except KeyError, TypeError, ValueError, OverflowError:
        received = datetime.now(UTC)
    thread = (
        message.get("threadId") if isinstance(message.get("threadId"), str) else None
    )
    return Event(
        SOURCE,
        "email_received",
        subject,
        f"https://mail.google.com/mail/?authuser={quote(account)}#all/{quote(message_id)}",
        account,
        sender or None,
        utc_timestamp(received),
        f"gmail:{account}:{message_id}",
        {
            "account": account,
            "message_id": message_id,
            "thread_id": thread,
            "from": sender,
            "to": _text(headers.get("to"), 300),
            "subject": subject,
            "snippet": _text(message.get("snippet")),
            "labels": ",".join(labels),
            "sent": "SENT" in labels,
        },
    )


def _label_event(account: str, history_id: str, change: dict) -> Event:
    added, removed = change["added"], change["removed"]
    parts = [f"+{label}" for label in added] + [f"-{label}" for label in removed]
    return Event(
        SOURCE,
        "label_changed",
        "labels " + " ".join(parts),
        f"https://mail.google.com/mail/?authuser={quote(account)}#all/{quote(change['id'])}",
        account,
        None,
        utc_timestamp(datetime.now(UTC)),
        f"gmail:{account}:labels:{history_id}:{change['id']}",
        {
            "account": account,
            "message_id": change["id"],
            "thread_id": change["thread"],
            "added": ",".join(added),
            "removed": ",".join(removed),
        },
    )


def _ref(item) -> tuple[str, str | None] | None:
    message = item.get("message") if isinstance(item, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("id"), str):
        return None
    thread = message.get("threadId")
    return message["id"], thread if isinstance(thread, str) else None


class _Refs:
    """The message and label references a history read collects, in order."""

    def __init__(self) -> None:
        self.added: list[str] = []
        self.labels: dict[tuple[str, str], dict] = {}

    def record(self, record: dict) -> None:
        for item in record.get("messagesAdded") or []:
            ref = _ref(item)
            if ref and ref[0] not in self.added:
                self.added.append(ref[0])
        for field, side in (("labelsAdded", "added"), ("labelsRemoved", "removed")):
            for item in record.get(field) or []:
                ref = _ref(item)
                if ref is None:
                    continue
                change = self.labels.setdefault(
                    (record["id"], ref[0]),
                    {"id": ref[0], "thread": ref[1], "added": [], "removed": []},
                )
                change[side] += [
                    label
                    for label in item.get("labelIds") or []
                    if isinstance(label, str)
                ]


def _collect(token: str, account: str, start: str) -> tuple[_Refs, str] | None:
    """Every history record since `start` and the latest history id; None when
    Gmail no longer has that history id."""
    refs = _Refs()
    latest = start
    query = {
        "startHistoryId": start,
        "historyTypes": ["messageAdded", "labelAdded", "labelRemoved"],
        "maxResults": HISTORY_PAGE,
    }
    while True:
        status, payload = _get(token, account, "/history", query)
        if status == 404:
            return None
        if status != 200:
            raise GmailRefused()
        for record in payload.get("history") or []:
            if isinstance(record, dict) and isinstance(record.get("id"), str):
                refs.record(record)
        if isinstance(payload.get("historyId"), str):
            latest = payload["historyId"]
        page = payload.get("nextPageToken")
        if not isinstance(page, str) or not page:
            return refs, latest
        query["pageToken"] = page


def _materialize(token: str, account: str, refs: _Refs) -> list[Event]:
    events = [event for mid in refs.added if (event := _message(token, account, mid))]
    return events + [
        _label_event(account, hid, change) for (hid, _), change in refs.labels.items()
    ]


def _history(token: str, account: str, start: str) -> tuple[list[Event], str] | None:
    """Changes since `start`; None when Gmail no longer has that history id."""
    collected = _collect(token, account, start)
    if collected is None:
        return None
    refs, latest = collected
    return _materialize(token, account, refs), latest


def _full_sync(token: str, account: str) -> tuple[list[Event], str]:
    status, profile = _get(token, account, "/profile")
    if status != 200 or not isinstance(profile.get("historyId"), str):
        raise GmailRefused()
    status, listed = _get(
        token, account, "/messages", {"maxResults": FULL_SYNC_MESSAGES}
    )
    if status != 200:
        raise GmailRefused()
    ids = [
        item["id"]
        for item in listed.get("messages") or []
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    ]
    events = [event for mid in ids if (event := _message(token, account, mid))]
    return events, profile["historyId"]


def poll(account: str) -> Callable[[str | None], tuple[list[Event], str | None]]:
    """The poll for one account: cursor is the last stored `historyId`."""

    def run(cursor: str | None) -> tuple[list[Event], str | None]:
        token = _token(account)
        if cursor:
            resumed = _history(token, account, cursor)
            if resumed is not None:
                return resumed
        return _full_sync(token, account)

    return run
