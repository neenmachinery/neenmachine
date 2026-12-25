"""Safe projections of the account and login wire protocol."""

import re
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from . import redaction

CALLBACK = "login_callback_submit_v1"
AUTHORIZE = {"claude": "claude.ai", "codex": "auth.openai.com"}
LOGIN_ERRORS = {
    "login_timeout": "Sign-in timed out.",
    "login_lock_timeout": "The account is busy. Try again.",
    "login_save_failed": "Sign-in could not be saved.",
    "login_port_in_use": "The host sign-in port is already in use.",
    "login_callback_error": "The provider did not complete sign-in.",
    "login_failed": "Sign-in failed.",
}
ACCOUNT_ID = r"(?:anthropic|codex):[a-z0-9_-]{1,32}"


def limit_notice(data):
    """The text for an `account_limit`: a reset only when zeta knows one.

    Without `reset_known`, `reset_local` is only zeta's next check time. The
    provider's own hint (`detail`, one printable line) is shown redacted.
    """
    reset = data.get("reset_local")
    if data.get("reset_known") is True:
        if isinstance(reset, str) and reset.isprintable() and 0 < len(reset) <= 80:
            return f"out of usage until {reset}"
        return "out of usage"
    notice = "out of usage; the provider gave no reset time"
    detail = data.get("detail")
    if isinstance(detail, str) and detail.isprintable() and 0 < len(detail) <= 300:
        notice += f" ({redaction.bounded(detail, 300)[0]})"
    return notice


def budget_notice(data):
    """The text for a `session_tree_budget_exhausted` error: the root still has
    an old zeta budget. A daily budget's window end is its reset."""
    window = data.get("session_tree_budget_window") if isinstance(data, dict) else None
    ends = timestamp(window.get("ends_at")) if isinstance(window, dict) else None
    if ends:
        reset = datetime.fromisoformat(ends).astimezone()
        return (
            f"out of usage until {reset.strftime('%b %d %H:%M %Z').lower()} "
            "(this conversation's old daily budget)"
        )
    return "out of usage (this conversation's old usage budget)"


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.isoformat() if parsed.tzinfo else None
    except TypeError, ValueError:
        return None


def _windows(rows, kinds):
    windows = []
    for window in rows if isinstance(rows, list) else []:
        if not isinstance(window, dict):
            continue
        kind, percent = window.get("kind"), window.get("used_percent")
        minutes, resets = (
            window.get("window_minutes"),
            timestamp(window.get("resets_at")),
        )
        if (
            kind in kinds
            and type(percent) in (int, float)
            and 0 <= percent <= 100
            and type(minutes) is int
            and minutes > 0
            and resets
        ):
            windows.append(
                {
                    "kind": kind,
                    "used_percent": percent,
                    "window_minutes": minutes,
                    "resets_at": resets,
                }
            )
    return windows


def usage(row):
    snapshot = row.get("snapshot") or {}
    captured = timestamp(snapshot.get("captured_at"))
    freshness = row.get("freshness")
    return {
        "freshness": freshness
        if freshness in ("now", "stale") and captured
        else "usage unknown",
        "snapshot": {
            "version": 1,
            "captured_at": captured,
            "source": "usage_endpoint",
            "windows": _windows(
                snapshot.get("windows"), ("five_hour", "seven_day", "primary")
            ),
            # Per-model weekly windows: shown, never the whole account's limit.
            "model_windows": _windows(
                snapshot.get("model_windows"), ("seven_day_opus", "seven_day_sonnet")
            ),
        }
        if captured and snapshot.get("source") == "usage_endpoint"
        else None,
        **({"error": "Usage refresh unavailable."} if row.get("error") else {}),
    }


def catalog(rows, resident):
    result = []
    for row in rows:
        account = row.get("account")
        if not isinstance(account, str) or not re.fullmatch(ACCOUNT_ID, account):
            continue
        label = row.get("label")
        result.append(
            {
                "id": account,
                "label": label[:200]
                if isinstance(label, str) and label.isprintable()
                else account,
                "available": row.get("available") is True,
                "current": resident is not None and row.get("current") is True,
                "default": row.get("default") is True,
                "usage": usage(row.get("usage") or {}),
            }
        )
    return result


def login_state(result, *, starting=None):
    state = result.get("state")
    if state not in ("idle", "pending", "succeeded", "failed", "cancelled"):
        raise ValueError("invalid login state")
    if state == "failed":
        code = (result.get("error") or {}).get("code")
        if code not in LOGIN_ERRORS:
            code = "login_failed"
        return {"state": state, "error": {"code": code, "message": LOGIN_ERRORS[code]}}
    if state == "pending" and starting:
        url = result.get("authorization_url")
        if not isinstance(url, str) or not 0 < len(url) <= 4096 or not url.isascii():
            raise ValueError("invalid authorization link")
        parts = urlsplit(url)
        allowed = {
            "code",
            "client_id",
            "response_type",
            "scope",
            "code_challenge",
            "code_challenge_method",
            "state",
            "redirect_uri",
            "id_token_add_organizations",
            "codex_cli_simplified_flow",
            "originator",
            "prompt",
        }
        params = parse_qs(parts.query, max_num_fields=20)
        if (
            parts.scheme != "https"
            or parts.netloc != AUTHORIZE[starting]
            or parts.path != "/oauth/authorize"
            or parts.fragment
            or not params.keys() <= allowed
            or params.get("code", ["true"]) != ["true"]
        ):
            raise ValueError("invalid authorization link")
        return {"state": state, "authorization_url": url}
    return {"state": state}
