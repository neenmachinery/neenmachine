"""Native agent configuration shared by the platform and service."""

from pathlib import Path

ACCOUNT_PROVIDERS = {"claude": "anthropic", "codex": "codex"}


def socket_path(data):
    return data / "agent" / "s" / "z"


def zeta_environment(data):
    """The private environment of the hosted zeta: its own home and account
    store, never the operator's ~/.zeta."""
    bun_bin = str(Path.home() / ".bun" / "bin")
    return {
        "ZETA_HOME": str(data / "agent" / "zeta"),
        "ZETA_ACCOUNT_HOME": str(data / "agent" / "accounts"),
        "HOME": str(data / "agent" / "home"),
        "PATH": f"/opt/homebrew/bin:{bun_bin}:/usr/bin:/bin",
    }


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


# Durable tool start and end times. zeta offers this and the epoch-gated
# MAIN_FEATURES below only on a home at their storage epoch (`bin/nm up agent`
# refuses an older home).
TOOL_TIMING = "tool_timing_v1"

MAIN_FEATURES = (
    "idempotent_new_session_v1",
    "abort_scope",
    "send_host_context",  # send_host_context: the channel envelope (D4)
    "session_history_fidelity",  # tool rows and cards from history (D6)
    "project_init_v1",  # a project root: relay and inbox need one
    TOOL_TIMING,  # tool durations in history and live frames
    # Exact trusted relay senders (ZETA-559, storage epoch 21).
    "relay_assignment_senders_v1",
    # Clear the root's legacy session-tree budget (ZETA-577, storage epoch 23).
    # The window feature makes a windowed root's budget visible on resume.
    "session_tree_budget_v1",
    "session_tree_budget_windows_v1",
    "session_tree_budget_set_v1",
)
ABORT_EXPECTED = "abort_expected_delivery"
# The memory review view (NM-260 R12) asks for these on its own controller
# connection, never on the resident one, so an engine without them only
# turns that view off.
MEMORY_FEATURES = (
    "projects",
    "projects-memory-v2",
    "project_writes_v1",
    "project_memory_entry_ops_v1",
    "state_read_v1",
    "memory_profile_kinds",
)
# The requests view (NM-260 E2) asks for these on its own controller
# connection, never on the resident one, so an engine without them only
# turns that view off.
REQUESTS_FEATURES = (
    "projects",
    "state_read_v1",
)
# Skill and role brief apply and rollback (NM-265 S5) ask for these on their
# own controller connection, never on the resident one. Every library write
# passes `refuse_secrets: true`, so an engine without `refuse_secrets_v1`
# refuses the apply before any write.
LIBRARY_FEATURES = (
    "library_read_v1",
    "library_write_v1",
    "refuse_secrets_v1",
)


# NM-260: the engine's MCP servers. `nm` is provisioning's own server: the
# tools view and its API never change it. Secrets live in MCP_ENV, the engine's
# private environment file, and a server definition names them only as ${NAME}.
RESERVED_MCP_SERVER = "nm"
# Optional, only on the tools view's sign-in connection: finish an MCP OAuth
# sign-in from another device. An engine without it keeps every other view.
MCP_AUTH_REMOTE = "mcp_auth_complete_v1"
MCP_ENV = "mcp.env"
MCP_ENV_NAME = r"[A-Z][A-Z0-9_]{0,127}"


def mcp_env_path(data):
    return data / "agent" / MCP_ENV


# NM-256: the one public ingress. Tailscale Funnel on WEBHOOK_HTTPS serves only
# LINQ_WEBHOOK_PATH, proxied to the agent's dedicated loopback webhook listener.
LINQ_WEBHOOK_PATH = "/webhooks/linq"
WEBHOOK_HTTPS = 8443
WEBHOOK_PORT_ENV = "NM_AGENT_WEBHOOK_PORT"


def webhook_port(env) -> int:
    """The agent's loopback Linq webhook listener port (default 8082)."""
    value = env.get(WEBHOOK_PORT_ENV) or "8082"
    if not (value.isascii() and value.isdecimal() and len(value) <= 5):
        raise ValueError(f"{WEBHOOK_PORT_ENV} must be a port number from 1 to 65535")
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError(f"{WEBHOOK_PORT_ENV} must be a port number from 1 to 65535")
    return port
