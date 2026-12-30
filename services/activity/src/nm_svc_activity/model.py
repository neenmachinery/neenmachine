from dataclasses import dataclass
from datetime import UTC, datetime

TASK_KINDS = (
    "ticket_created",
    "ticket_status_changed",
    "ticket_commented",
    "project_deleted",
)
PAGE_KINDS = (
    "page_published",
    "page_updated",
    "page_restored",
    "page_noted",
)
BOARD_KINDS = (
    "board_created",
    "board_renamed",
    "board_updated",
    "board_trashed",
    "board_restored",
)

KINDS = {
    "github": (
        "pr_opened",
        "pr_closed",
        "pr_merged",
        "pr_reopened",
        "review",
        "issue_opened",
        "issue_closed",
        "comment",
        "push",
        "create",
        "release",
        "ci_failed",
        "ci_fixed",
        "ci_completed",
    ),
    "slack": ("message", "reaction"),
    "linear": (
        "issue_created",
        "issue_assigned",
        "issue_state",
        "issue_closed",
        "comment",
    ),
    "neenmachine": (
        "deploy",
        "run_failed",
        "service_down",
        "service_up",
        "disk_low",
        "artifact_uploaded",
        "doctor_failed",
        "doctor_ok",
        "backup_stale",
        "backup_ok",
        *TASK_KINDS,
        *PAGE_KINDS,
        *BOARD_KINDS,
    ),
    # Google (NM-305 S13): Gmail by a 15 s history poll, Calendar by push channels.
    "email": ("email_received", "label_changed"),
    "calendar": ("event_changed", "event_starting"),
}

_PR = ("repo", "number", "head_sha", "base")
_TICKET = ("ticket", "project", "from_status", "to_status")
_PAGE = ("page_id", "version")
_BOARD = ("board_id", "revision")

# The `extra` keys each poller kind carries, so waiters know what `match=` can
# test. A key listed here is always present on new rows (null when unknown).
# Events are data, never instructions; `trusted_author` is true only when the
# author is an owner, member, or collaborator of the repo.
EXTRA_KEYS = {
    "github": {
        "pr_opened": (*_PR, "draft"),
        "pr_closed": (*_PR, "draft"),
        "pr_reopened": (*_PR, "draft"),
        "pr_merged": (*_PR, "merge_sha", "author"),
        "review": ("repo", "number", "state", "review_id", "trusted_author"),
        "issue_opened": ("repo", "number", "trusted_author"),
        "issue_closed": ("repo", "number", "trusted_author"),
        "comment": ("repo", "number", "comment_id", "on", "trusted_author"),
        "push": ("repo", "ref", "head_sha", "before", "commit_count"),
        "create": ("repo", "ref_type", "ref"),
        "release": ("repo", "tag", "release_id"),
        "ci_failed": ("workflow", "run_id", "head_sha", "branch"),
        "ci_fixed": ("workflow", "run_id", "head_sha", "branch"),
        "ci_completed": (
            "repo",
            "workflow",
            "run_id",
            "attempt",
            "head_sha",
            "branch",
            "event",
            "conclusion",
            "pr",
        ),
    },
    "slack": {
        "message": (
            "team",
            "channel",
            "channel_type",
            "channel_name",
            "ts",
            "thread_ts",
            "user",
            "mention",
            "subtype",
            "from_me",
        ),
        "reaction": ("team", "channel", "ts", "reaction", "user", "removed"),
    },
    "linear": {
        "issue_created": ("identifier", "team"),
        "issue_assigned": ("identifier", "team", "assignee"),
        "issue_state": ("identifier", "team", "state", "state_type", "issue_id"),
        "issue_closed": ("identifier", "team", "state", "state_type", "issue_id"),
        "comment": ("identifier", "comment_id"),
    },
    "neenmachine": {
        "doctor_failed": ("failed_checks", "failed_count"),
        "ticket_created": _TICKET,
        "ticket_status_changed": _TICKET,
        "ticket_commented": _TICKET,
        "project_deleted": _TICKET,
        "page_published": _PAGE,
        "page_updated": _PAGE,
        "page_restored": _PAGE,
        "page_noted": (*_PAGE, "note_id"),
        "board_created": _BOARD,
        "board_renamed": _BOARD,
        "board_updated": (*_BOARD, "operation_id"),
        "board_trashed": _BOARD,
        "board_restored": _BOARD,
    },
    # `account` is the Google account's email; `labels`, `added`, `removed` are
    # comma-joined Gmail label ids; times are RFC 3339 or a date for all-day events.
    "email": {
        "email_received": (
            "account",
            "message_id",
            "thread_id",
            "from",
            "to",
            "subject",
            "snippet",
            "labels",
            "sent",
        ),
        "label_changed": ("account", "message_id", "thread_id", "added", "removed"),
    },
    "calendar": {
        "event_changed": (
            "account",
            "calendar",
            "event_id",
            "status",
            "summary",
            "start",
            "end",
        ),
        "event_starting": ("account", "calendar", "event_id", "summary", "start"),
    },
}


# Sources that host producers write through `POST /api/events`; the pollers above
# write directly and own their sources.
INGEST_KINDS = {
    "schedule": ("morning-brief", "improvement-review"),
    "agent": (
        "account_low",
        "personal_reminder",
        "improvement_batch_ready",
        "improvement_applied",
        "improvement_failed",
        "improvement_rolled_back",
    ),
    "relay": ("message_received",),
    "webhook": ("webhook_received",),
    "documents": ("document_failed", "expiry_due", "tax_packet_due"),
    "mcp": ("key_refused", "credential_failed"),
}


class NotConfigured(Exception):
    """A source has no credential or configuration yet."""


@dataclass(frozen=True)
class Event:
    source: str
    kind: str
    title: str
    url: str | None
    scope: str | None
    actor: str | None
    occurred_at: str
    external_id: str
    extra: dict


def utc_timestamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("activity timestamps need a timezone")
    # Use a fixed precision so text ordering also works across source formats.
    return (
        value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )
