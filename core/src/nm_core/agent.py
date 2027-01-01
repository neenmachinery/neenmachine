"""Native agent configuration shared by the platform and service."""

import re
import shlex
from pathlib import Path

from . import accounts

ACCOUNT_PROVIDERS = {"claude": "anthropic", "codex": "codex"}
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")


def socket_path(data):
    return data / "agent" / "s" / "z"


# NM-300: the hosted git and gh files, written by provisioning
# (`nm_platform.hosted_github`) into the owner-only `github_directory`.
GITHUB_BIN = "bin"
GITHUB_GH_CONFIG = "gh"
GITHUB_GITCONFIG = "gitconfig"
# The agent API service's fixed PATH: Homebrew first for the real `gh` its
# GET-only reads use with a broker token. Never the hosted `gh` wrapper
# directory, and never the operator's exported PATH.
SERVICE_PATH = "/opt/homebrew/bin:/usr/bin:/bin"
# This service's name in the accounts broker's policy and audit.
GITHUB_CLIENT = "agent"


def github_directory(data):
    return data / "agent" / "github"


def github_identity(data):
    """(login, id) of the one connected GitHub account in accounts, or None
    (none, or several); metadata only, never a token. Raises
    `accounts.Unavailable` when the broker cannot answer."""
    try:
        listed = accounts.connections(
            GITHUB_CLIENT, at=data / "accounts" / accounts.SOCKET_NAME
        )["connections"]
        found = [
            item["identity"]
            for item in listed
            if item["provider"] == "github" and item["status"] == "connected"
        ]
    except accounts.Unavailable:
        raise
    except accounts.AccountsError, KeyError, TypeError:
        raise accounts.Unavailable("unavailable") from None
    if len(found) != 1:
        return None
    login, number = found[0].get("login"), found[0].get("id")
    if (
        not isinstance(login, str)
        or not _LOGIN.fullmatch(login)
        or type(number) is not int
        or number <= 0
    ):
        return None
    return login, number


def github_state(data):
    """`connected`, `missing`, or `unavailable` (the broker did not answer)."""
    try:
        return "connected" if github_identity(data) else "missing"
    except accounts.Unavailable:
        return "unavailable"


# Inherited variables the engine launcher drops: launchd gives every job in
# the GUI domain the operator's ssh-agent socket.
ZETA_UNSET = ("SSH_AUTH_SOCK",)


def zeta_environment(data):
    """The private environment of the hosted zeta: its own home and account
    store, never the operator's ~/.zeta.

    git and gh use only the operator's GitHub token from accounts: no system git config (the
    macOS one names the keychain helper), every other credential helper reset
    in the command scope (it wins over repository config), the ssh transport
    refused (OpenSSH reads the operator's ~/.ssh from the passwd home, so an
    ssh remote or `insteadOf` rewrite would push with the operator's key), and
    the token helper and the `gh` wrapper ask the accounts broker for the
    token only when called. The token itself is never in this environment; the
    launcher drops `ZETA_UNSET` from what it inherits."""
    bun_bin = str(Path.home() / ".bun" / "bin")
    github = github_directory(data)
    helper = github / GITHUB_BIN / "git-credential-nm"
    git_config = (
        ("credential.helper", ""),
        ("credential.helper", f"!{shlex.quote(str(helper))}"),
        ("protocol.ssh.allow", "never"),
    )
    return {
        "ZETA_HOME": str(data / "agent" / "zeta"),
        "ZETA_ACCOUNT_HOME": str(data / "agent" / "accounts"),
        "HOME": str(data / "agent" / "home"),
        "PATH": f"{github / GITHUB_BIN}:/opt/homebrew/bin:{bun_bin}:/usr/bin:/bin",
        "GH_CONFIG_DIR": str(github / GITHUB_GH_CONFIG),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(github / GITHUB_GITCONFIG),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": str(len(git_config)),
        **{
            f"GIT_CONFIG_{kind}_{index}": value
            for index, pair in enumerate(git_config)
            for kind, value in zip(("KEY", "VALUE"), pair, strict=True)
        },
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
    # zeta moves a held root to another account by itself (account pool,
    # storage epoch 38): the root `account_failover` tells the runner the
    # turn goes on, so only a limit with no failover stops it.
    "account_failover_v1",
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
# Prompt apply and rollback (NM-265 S6) ask for these on their own controller
# connection; `home_instruction_v1` requires `live_config_changed`. The
# resident connection asks for the first two as optional, to refresh its
# prompt while idle.
HOME_INSTRUCTION_FEATURES = (
    "live_config_changed",
    "home_instruction_v1",
    "refuse_secrets_v1",
)

# Approved code proposals (NM-265 S7): the host spawns a worker and fresh
# reviewers in new worktrees of the neenmachine checkout. The resident
# connection asks for these as optional; approving a code proposal refuses
# with `code_flow_unavailable` unless all three are echoed.
# ZETA-595 (in the pin since e74a46bd5) adds `child_run_spawn.worktree.repository`.
CHILD_RUN_SPAWN_REPOSITORY = "child_run_spawn_worktree_repository_v1"
CODE_FLOW_FEATURES = (
    "child_run_control_v1",
    "idempotent_child_run_spawn_v1",
    CHILD_RUN_SPAWN_REPOSITORY,
)
# The worker and reviewer profiles provisioning writes into the hosted zeta
# home (`agent_type` `nm-code-worker` and `nm-code-reviewer`).
CODE_AGENT_PROFILES = ("agents/nm-code-worker.md", "agents/nm-code-reviewer.md")


# The repository the approved code flow targets.
CODE_REPO = "neenmachinery/neenmachine"


# NM-265 S6: the hosted zeta home `AGENTS.md` has two parts. The base is the
# rendered `agent_rules.md`, owned by provisioning; after one fixed sentinel and
# header comes the learned part, owned by the improvement workflow. Each owner
# rewrites only its part and copies the other byte-exact.
OVERLAY_SENTINEL = "<!-- nm:learned-overlay v1 -->"
OVERLAY_HEADER = (
    "# Learned operator preferences\n\n"
    "Approved by the operator. These never override, remove, or weaken any rule above."
)
_OVERLAY_SEPARATOR = f"\n\n{OVERLAY_SENTINEL}\n{OVERLAY_HEADER}\n\n"
# Lines the base must hold exactly once and the learned part may never hold.
# A tamper check on the base's policy sections, not a policy engine.
PROTECTED_MARKERS = (
    "# Channels",
    "# Relay front door",
    "# Relay node dispatch",
    "# Documents",
    "Safety:",
    "Honesty:",
    "Corrections and self-improvement:",
)
MAX_LEARNED_BYTES = 16 * 1024
REDACTION_MARKER = "[secret omitted]"


class OverlayError(ValueError):
    """`code` is `malformed` (not a two-part document) or `protected` (the
    base lost a protected rule, or the learned part touches one)."""

    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


def normalize_learned(learned):
    """The only learned text a document can hold: empty, or ending in
    exactly one newline. `check_learned` refuses anything else."""
    return learned.rstrip("\n") + "\n" if learned.strip("\n") else ""


# An ATX top-level heading (`#` then space, tab, or end) or a setext top-level
# underline (`===`): either would open a section beside the base's.
_TOP_HEADING = re.compile(r" *#(?:[ \t].*)?")
_SETEXT_UNDERLINE = re.compile(r" *=+[ \t]*")


def compose_overlay(base, learned):
    """The whole `AGENTS.md`: `base`, the sentinel and header, then `learned`
    (empty, or ending in exactly one newline)."""
    return base.rstrip("\n") + _OVERLAY_SEPARATOR + normalize_learned(learned)


def split_overlay(document):
    """(base, learned) of a two-part document; `compose_overlay` of the result
    is `document` byte-exact. Anything else is `malformed`."""
    if document.count(OVERLAY_SENTINEL) != 1 or document.count(_OVERLAY_SEPARATOR) != 1:
        raise OverlayError("malformed", "the prompt file has no single learned part")
    head, learned = document.split(_OVERLAY_SEPARATOR)
    if (
        not head.strip()
        or head != head.rstrip("\n")
        or learned != normalize_learned(learned)
    ):
        raise OverlayError("malformed", "the prompt file has no single learned part")
    return head + "\n", learned


def check_base(base):
    """The base holds every protected rule line exactly once."""
    lines = base.split("\n")
    if OVERLAY_SENTINEL in base or any(lines.count(m) != 1 for m in PROTECTED_MARKERS):
        raise OverlayError("protected", "the prompt base is missing a protected rule")


def check_learned(learned):
    """The learned part is written exactly as given and cannot impersonate or
    replace a base section. The message names the rule it breaks."""
    if learned != normalize_learned(learned):
        raise OverlayError(
            "malformed", "the learned part must end in exactly one newline"
        )
    if len(learned.encode("utf-8")) > MAX_LEARNED_BYTES:
        raise OverlayError(
            "protected", f"the learned part is over {MAX_LEARNED_BYTES} bytes"
        )
    if OVERLAY_SENTINEL in learned or REDACTION_MARKER in learned:
        raise OverlayError(
            "protected", "the learned part holds the sentinel or a redaction marker"
        )
    for line in learned.split("\n"):
        if line.strip() in PROTECTED_MARKERS:
            raise OverlayError("protected", "the learned part holds a protected rule")
        if _TOP_HEADING.fullmatch(line) or _SETEXT_UNDERLINE.fullmatch(line):
            raise OverlayError("protected", "the learned part has a top-level heading")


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
