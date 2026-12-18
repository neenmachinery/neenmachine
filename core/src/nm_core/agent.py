"""Native agent configuration shared by the platform and service."""

ACCOUNT_PROVIDERS = {"claude": "anthropic", "codex": "codex"}


def socket_path(data):
    return data / "agent" / "s" / "z"


def workspace_path(data):
    """zeta serve's cwd; registered as the main thread's zeta project."""
    return data / "agent" / "workspace"


FEATURES = (
    "session_mcp_bindings",
    "delivery_id",
    "delivery_session_guard",
    "user_message_delivery_id",
    "multi_controller",
    "approval_reconnect",
    "approval_history",
    "approval_restart_reason",
    "mcp_management_v1",
    "turn_reconnect",
    "resume_attach",
    "session_replay_seq",
    "in_flight_replay",
    "served_turn_end",
    "account_list_idle_v1",
)


Z2_FEATURE = "notification_context_v1"
Z2_REGISTER = "notification_context_register"
# Durable tool start and end times; zeta offers it only on a home at the
# storage epoch that stores them (`bin/nm up agent` refuses an older home).
TOOL_TIMING = "tool_timing_v1"

MAIN_FEATURES = (
    Z2_FEATURE,
    "notification_context_terminal_association_v1",
    "idempotent_new_session_v1",
    "session_tree_budget_v1",
    "session_tree_budget_windows_v1",
    "abort_scope",
    "send_host_context",  # send_host_context: the channel envelope (D4)
    "session_history_fidelity",  # tool rows and cards from history (D6)
    "project_init_v1",  # a project root: relay and inbox need one
    TOOL_TIMING,  # tool durations in history and live frames
)
ABORT_EXPECTED = "abort_expected_delivery"
EVENT_LIMIT = 200
TOKEN_LIMIT = 5_000_000
