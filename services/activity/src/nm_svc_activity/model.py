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
    ),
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
    "email": ("email_received",),
    "documents": ("document_failed", "expiry_due", "tax_packet_due"),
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
