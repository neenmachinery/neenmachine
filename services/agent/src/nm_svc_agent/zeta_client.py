"""The private zeta serve wire protocol. Never expose error bodies to callers."""

import asyncio
import json
import logging
import os
import re
import sqlite3
import stat
import traceback
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from uuid import uuid4

from nm_core.agent import (
    ABORT_EXPECTED,
    CODE_FLOW_FEATURES,
    FEATURES,
    HOME_INSTRUCTION_FEATURES,
    MAIN_FEATURES,
    RESERVED_MCP_SERVER,
    workspace_path,
)
from nm_core.config import data_dir
from nm_core.db import DatabaseBusy

from . import (
    accounts,
    audit,
    automations,
    code_flow,
    context,
    fleet,
    improvement_tools,
    improvements,
    media,
    message_tool,
    personal_tools,
    tapback,
    watch_tools,
)
from ._main_replay import (
    child_completions,
    completed_turns,
    cursor_group_end,
    plan_stop,
    tool_identity,
    tool_status,
    valid_approval_request_id,
)
from .conversations import key, now
from .main_thread import (
    ReplyRefused,
    ThreadInvariant,
    UsageLimit,
    host_context,
    step_id,
    tool_message,
    utc_now,
)
from .relay_trust import AGENT_NODES_ENV, trusted_senders
from .steps import Call, LiveReasoning, ObservedSteps, Reasoning

_LOG = logging.getLogger(__name__)
# e30673e08 model_catalog exposes membership, but not provider defaults.
# Keep these in sync with the pin's zeta/models/catalog.py:DEFAULT_MODELS.
DEFAULT_MODELS = {"claude": "claude-sonnet-4-6", "codex": "gpt-5.6-luna"}
# Comma-separated exact relay sender addresses (`<slug>/<project_id>/<name>`)
# trusted to assign work to the main thread; unset or empty: information only.
RELAY_SENDERS_ENV = "NM_AGENT_RELAY_SENDERS"
# The automatic memory updater uses the configured provider's account. zeta
# defaults `[memory] model` to a codex model; these must be in the pin's
# zeta/models/catalog.py:PROVIDER_MODELS for the same provider.
MEMORY_MODELS = {"claude": "claude-haiku-4-5", "codex": "gpt-5.6-luna"}
DELTA_CHARS = 8000  # largest live reply increment per frame
# Budget projections zeta puts on a budgeted root's resume (cumulative, window).
BUDGET_PROJECTIONS = ("session_tree_budget", "session_tree_budget_window")


def relay_senders():
    """The configured trusted relay senders, canonical: trimmed, deduped, sorted."""
    raw = os.environ.get(RELAY_SENDERS_ENV, "")
    return sorted({part.strip() for part in raw.split(",") if part.strip()})


def _budget_active(result):
    """Whether a resume result shows a budget that is not cleared."""
    return any(
        isinstance(result.get(name), dict) and result[name].get("state") != "cleared"
        for name in BUDGET_PROJECTIONS
    )


def _lacks_full_toolset(metadata):
    """Whether a root cannot offer every zeta tool, from its stored metadata.

    zeta stores tool allow/deny lists at creation, and offers relay and inbox
    only to a root that belongs to a project.
    """
    return (
        not metadata.get("project_id")
        or metadata.get("tool_allow") is not None
        or bool(metadata.get("tool_deny"))
        or bool(metadata.get("tool_allow_layers"))
    )


class Unavailable(Exception):
    def __init__(self, message, cause="stream_interrupted"):
        super().__init__(message)
        self.cause = cause


def _block_detail(exc):
    """Exception class, fixed message, and raising frame; never payload text.

    Only ThreadInvariant messages are fixed strings. Other messages can carry
    history or user text, so they are left out: the frame locates the fault.
    """
    frame = traceback.extract_tb(exc.__traceback__)[-1:] or None
    where = f"{os.path.basename(frame[0].filename)}:{frame[0].lineno}" if frame else "-"
    message = str(exc) if isinstance(exc, ThreadInvariant) else "-"
    return f"error={type(exc).__name__} detail={message} at={where}"


class Rejected(Exception):
    def __init__(self, error):
        super().__init__()
        code = error.get("code")
        self.code = code if type(code) is int else None
        self.data = error.get("data")
        data = error.get("data")
        code = data.get("code") if isinstance(data, dict) else None
        self.safe_code = code if isinstance(code, str) else None
        reason = data.get("reason") if isinstance(data, dict) else None
        self.callback_reason = (
            reason
            if self.code == -32602
            and reason in ("callback_url_invalid", "state_mismatch")
            else None
        )
        self.context_code = (
            data.get("code") if self.code == -32602 and isinstance(data, dict) else None
        )


class Client:
    def __init__(self, reader, writer):
        self.writer = writer
        self.requests = {}
        self.events = asyncio.Queue(maxsize=256)
        self.number = 0
        self.host_context = False
        self.capabilities = []
        self.observe_frame = None
        self.reader = asyncio.create_task(self._read(reader))

    @classmethod
    async def connect(cls, path):
        try:
            parent, socket = await asyncio.to_thread(
                lambda: (path.parent.stat(), path.lstat())
            )
            if stat.S_IMODE(parent.st_mode) != 0o700:
                raise Unavailable(
                    "engine socket directory is not private", "socket_unavailable"
                )
            if not stat.S_ISSOCK(socket.st_mode):
                raise Unavailable("engine socket is invalid", "socket_unavailable")
            async with asyncio.timeout(2):
                return cls(*await asyncio.open_unix_connection(path, limit=2**20))
        except OSError, TimeoutError:
            raise Unavailable(
                "engine socket unavailable", "socket_unavailable"
            ) from None

    async def account_hello(self):
        info = await self.call(
            "hello",
            protocol_version="1.2",
            features=(*FEATURES, context.FEATURE, accounts.CALLBACK),
        )
        self.check_hello(info, FEATURES)
        self.check_mcp(await self.call("mcp_server_list", scope="effective"))
        return info["instance_id"]

    def check_hello(self, info, required):
        caps = info.get("capabilities")
        features = caps.get("features") if isinstance(caps, dict) else None
        if (
            not isinstance(features, list)
            or not all(isinstance(f, str) for f in features)
            or not set(required) <= set(features)
            or info.get("protocol_version") != "1.2"
            or not isinstance(info.get("instance_id"), str)
            or not info["instance_id"]
        ):
            raise Unavailable(
                "engine capabilities do not match the pin", "protocol_mismatch"
            )
        if (
            info.get("enforce_approvals") is not False
            or info.get("default_approval_mode") != "allow"
        ):
            raise Unavailable(
                "engine approval policy does not match the configured mode",
                "policy_mismatch",
            )
        self.capabilities = sorted(
            set(features).intersection((*required, context.FEATURE, accounts.CALLBACK))
        )

    @staticmethod
    def check_mcp(listing):
        items = listing.get("data", {}).get("items", [])
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise Unavailable("invalid MCP listing", "mcp_unavailable")
        if not any(
            item.get("name") == RESERVED_MCP_SERVER
            and item.get("scope") == "user"
            and item.get("enabled") is True
            and item.get("trusted") is True
            for item in items
        ):
            raise Unavailable(
                "trusted agent MCP server is not configured", "mcp_unavailable"
            )
        return items

    async def call(self, method, /, *, deadline=None, **params):
        """One request; `deadline` overrides the default reply timeout (s)."""
        if self.reader.done():
            raise Unavailable("engine disconnected")
        self.number += 1
        number = self.number
        future = asyncio.get_running_loop().create_future()
        self.requests[number] = future
        try:
            async with asyncio.timeout(deadline or (15 if method != "hello" else 3)):
                self.writer.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": number,
                            "method": method,
                            "params": params,
                        }
                    ).encode()
                    + b"\n"
                )
                await self.writer.drain()
                frame = await future
            if frame is None:
                raise Unavailable("engine disconnected")
            if "error" in frame:
                raise Rejected(frame["error"])
            result = frame.get("result")
            if not isinstance(result, dict):
                raise Unavailable("invalid engine reply")
            return result
        except OSError, TimeoutError:
            self.writer.close()
            raise Unavailable("engine did not respond") from None
        finally:
            self.requests.pop(number, None)

    async def _read(self, reader):
        try:
            while line := await reader.readline():
                frame = json.loads(line)
                if frame.get("method") == "event":
                    params = frame["params"]
                    if self.observe_frame is not None:
                        self.observe_frame(params)
                    self.events.put_nowait(params)
                    # Let the consumer drain a burst already buffered by the socket.
                    if self.events.qsize() % 64 == 0:
                        await asyncio.sleep(0)
                elif (
                    future := self.requests.get(frame.get("id"))
                ) and not future.done():
                    future.set_result(frame)
        except (
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            OSError,
            asyncio.QueueFull,
        ):
            pass
        finally:
            self.writer.close()
            for future in self.requests.values():
                if not future.done():
                    future.set_result(None)
            if self.events.full():
                self.events.get_nowait()
            self.events.put_nowait(None)

    async def close(self):
        self.writer.close()
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        try:
            async with asyncio.timeout(1):
                await self.writer.wait_closed()
        except OSError, TimeoutError:
            pass


# Seconds between joins after a retryable state_unavailable, before a block.
HISTORY_RETRY_DELAYS = (0.5, 1, 2)
# zeta (account_failover_v1) fails a held root over to another account by
# itself: `account_limit` comes first, then, once zeta has moved, one root
# `account_failover`. A limit with no failover within this many seconds is a
# true hold (every account spent): the runner stops that turn.
FAILOVER_GRACE_SECONDS = 30.0
# zeta ends a hold on the same account (a reset passed, a re-login, or its
# failover `resumed` outcome, which sends no frame) when the provider answers:
# every provider starts its answer with `message_start`, the frame zeta's own
# hold tracking ends a hold on (`_HOLD_ENDS`). Tool frames are no sign: a
# root-owned background child's finish sends a root `tool_end` at any time,
# also while the root's own request is held.
RUNNING_AGAIN = frozenset({"message_start"})


def _history_gap(exc):
    return exc.code == -32005 and exc.data == {
        "code": "state_unavailable",
        "retryable": True,
    }


# zeta ZETA-602: `cause`, `outcome`, and `request_tokens` on the resident's
# compaction events. The `session_compact` method it also adds is not used.
SESSION_COMPACT = "session_compact_v1"
# Optional on the resident connection: a conditional abort, and (NM-265 S6)
# the idle refresh of an approved prompt change. Without them the thread runs
# as before; a prompt change then loads at the next restart.
RESIDENT_OPTIONAL = (
    ABORT_EXPECTED,
    SESSION_COMPACT,
    *HOME_INSTRUCTION_FEATURES[:2],
    *CODE_FLOW_FEATURES,
)


async def negotiate(client):
    """Negotiate the resident features; returns the optional ones zeta echoed."""
    required = (*FEATURES, *MAIN_FEATURES)
    info = await client.call(
        "hello",
        protocol_version="1.2",
        features=(*required, *RESIDENT_OPTIONAL),
    )
    upgrade = info.get("storage_upgrade")
    if isinstance(upgrade, dict) and set(required).intersection(
        upgrade.get("unavailable_features") or ()
    ):
        raise Unavailable(
            "engine home needs a storage-format advance for required features",
            "protocol_mismatch",
        )
    client.check_hello(info, required)
    # NM-260: the operator's own servers may sit beside `nm` (the tools view).
    client.check_mcp(await client.call("mcp_server_list", scope="effective"))
    return set(RESIDENT_OPTIONAL) & set(info["capabilities"]["features"])


async def probe(path):
    client = await Client.connect(path)
    try:
        await negotiate(client)
    finally:
        await client.close()


class Problem(Exception):
    def __init__(self, status, code, detail, *, metadata=None, retry_after=None):
        self.status, self.code, self.detail = status, code, detail
        self.metadata = metadata or {}
        self.headers = (
            {"Retry-After": str(retry_after)} if retry_after is not None else None
        )


def _track_history_identities(rows, seen):
    if not isinstance(rows, list) or any(
        not isinstance(row["id"], str) or not row["id"] for row in rows
    ):
        raise ThreadInvariant("invalid history rows")
    # The exact approval-history projection uses the enclosing message
    # id for each request row; request_id disambiguates those shadows.
    identities = [
        (row["id"], valid_approval_request_id(row))
        if row.get("event") == "approval_request"
        else (row["id"], None)
        for row in rows
    ]
    if len(identities) != len(set(identities)) or seen.intersection(identities):
        raise ThreadInvariant("duplicate history identity")
    seen.update(identities)


def _require_replay_frame(frame, session, stream, seq):
    if (
        frame["stream_id"] != stream
        or frame["session_id"] != session
        or type(frame.get("seq")) is not int
        or frame["seq"] != seq
    ):
        raise ThreadInvariant("invalid subscription sequence")


def _idle_compaction_frame(frame):
    return (
        frame["event"] in ("compaction_start", "compaction_end")
        and frame.get("agent_instance_id") is None
    )


def _replay_status(joined, old_stream):
    replay = joined["replay"]
    stream = replay["stream_id"]
    if (
        not isinstance(stream, str)
        or not stream
        or stream == old_stream
        or replay["history_seq"] != 0
    ):
        raise ThreadInvariant("invalid replay baseline")
    status = joined["status"]
    if (
        status["state"] not in ("idle", "running", "tool")
        or not isinstance(status["pending_approvals"], list)
        or status["pending_approvals_truncated"] is not False
    ):
        raise ThreadInvariant("unsupported session status")
    return stream, status["state"] == "idle", status["pending_approvals"]


def _replay_foreground(active, owner, idle):
    """True when the open tail is the active delivery's running turn."""
    return (
        active is not None
        and not idle
        and owner.kind == "delivery"
        and owner.delivery_id == active.delivery_id
    )


class PublicationFailed(RuntimeError):
    """A local view could not be published; its durable source is unchanged."""


class MainThreadRunner:
    """One dormant resident controller for the main thread.

    run(stop) holds one attached controller: it reconciles, drains the FIFO,
    and then waits for a local wake (enqueue, stop request, cause) or a server
    frame, until a block or until `stop` is set at an idle point. Cancel the
    task to stop at once. No timer retries a blocked controller; the future
    composition owns reconnect backoff.

    The optional local publisher receives (conversation_id, kind, data). It
    must apply a repeated (kind, data["id"]) as an upsert, not a new effect.
    A fresh runner republishes committed messages and the latest status, not
    outbound deliveries. A failed publication interrupts this wake.

    The optional `hold` takes the queued events in dispatch order and returns
    how many seconds to wait before claiming the next one (0 to go now). The
    runner rechecks at that time or at the next local wake; it never holds an
    event that is already dispatching or running. `MainThread.claim_next`
    unconditionally joins consecutive same-chat iMessage texts at claim.

    The optional `outbox_ready` is called with no arguments after `message()`
    commits its outbox row, so the channel sends it now instead of at its next
    tick.
    """

    def __init__(
        self,
        thread,
        path,
        *,
        tools=None,
        revision=None,
        publish=None,
        hold=None,
        outbox_ready=None,
        memory=None,
    ):
        self.thread = thread
        self._hold = hold
        self._outbox_ready = outbox_ready
        self._hold_timer = None
        self.path = path
        self._memory = memory
        self._library = None
        self._client = None
        self.last_reconnect_at = None
        # Root budget clear (cleared, none, failed) and relay sender sync
        # (set, refused) of the last attachment; None before one.
        self.budget = None
        self.relay_senders = None
        self.tools = tools
        self.revision = revision
        self.lock = asyncio.Lock()
        self._publish = publish
        self._published_message = 0
        self._published_status = None
        # Set by every local input; the attached controller handles it.
        self.wake = asyncio.Event()
        self.attached = asyncio.Event()
        self._getter = None
        self._abort_proof = None
        self._aborts_sent = set()
        self._conditional_abort = False
        # NM-265 S6: the owner connection can refresh the idle prompt.
        self._home_instruction = False
        # NM-265 S7: the owner connection can spawn code-flow children; set
        # wakes the code-flow poller (a child finished).
        self.code_flow_ready = False
        self.code_kick = asyncio.Event()
        self._last_replay = None
        self._steer_proven = False
        self._composite_turn_id = None
        self._need_replay = False
        self._uncertain_stop = False
        self._idle_write = asyncio.Lock()
        self._live_turn = None
        # (delivery id, turn id) of the last proven foreground delivery turn.
        self._delivery_turn = None
        self._usage_limits = {}
        # Turn id -> loop time its limit becomes a hold, unless zeta fails over.
        self._hold_after = {}
        self._grace_timer = None
        self.steps = ObservedSteps()
        self.reasoning = LiveReasoning()
        # A restricted new root retires its operation id once per process, so
        # retries after the block reuse one root instead of creating one each.
        self._retired_restricted = False
        # (session_id, started_at) of an in-flight compaction_start on the root.
        self._compaction_start = None

    @property
    def memory(self):
        if self._memory is None:
            from .memory import Memory

            self._memory = Memory(self.path, self)
        return self._memory

    @property
    def library(self):
        if self._library is None:
            from .zeta_instructions import Targets

            self._library = Targets(self.path)
        return self._library

    def connection_status(self):
        client = self._client
        connected = client is not None and not client.reader.done()
        return {
            "protocol_version": "1.2" if connected else None,
            "capabilities": client.capabilities if connected else [],
            "last_reconnect_at": self.last_reconnect_at,
            "budget": self.budget,
            "relay_senders": {
                "configured": len(relay_senders()),
                "state": self.relay_senders,
            },
            "connected": connected,
        }

    async def cancel(self, event_id, *, channel, external_thread=None, expect):
        """Stop an event within the requester's scope (MainThread.cancel)."""
        result = await self.thread.cancel(
            event_id, channel=channel, external_thread=external_thread, expect=expect
        )
        self.wake.set()
        return result

    async def stop_chat(self, external_thread):
        """Atomically stop an iMessage chat, including hidden steering sources."""
        result = await self.thread.stop_chat(external_thread)
        self.wake.set()
        return result

    async def run(self, stop):
        async with self.lock:
            await self._publish_committed()
            while await self._attach(stop):
                pass  # Rebound: attach to the new root on a fresh controller.
            await self._publish_committed()

    async def _attach(self, stop):
        """One controller connection; True when the main thread moved to a new root."""
        client = None
        try:
            client = await Client.connect(self.path)
            optional = await negotiate(client)
            self._conditional_abort = ABORT_EXPECTED in optional
            self._home_instruction = set(HOME_INSTRUCTION_FEATURES[:2]) <= optional
            self.code_flow_ready = set(CODE_FLOW_FEATURES) <= optional
            return await self._run_bound(client, stop)
        except Unavailable as exc:
            # Unavailable messages are fixed strings: they name the gate.
            _LOG.warning("main thread blocked cause=%s: %s", exc.cause, exc)
            await self.thread.block(exc.cause)
        except Rejected as exc:
            _LOG.warning("main thread blocked cause=engine_rejected code=%s", exc.code)
            await self.thread.block("engine_rejected")
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            DatabaseBusy,
            sqlite3.Error,
        ) as exc:
            _LOG.warning(
                "main thread blocked cause=reconciliation_invalid %s",
                _block_detail(exc),
            )
            await self.thread.block("reconciliation_invalid")
        finally:
            self._client = None
            self.attached.clear()
            if self._hold_timer is not None:
                self._hold_timer.cancel()
                self._hold_timer = None
            if self._getter:
                self._getter.cancel()
                self._getter = None
            self._abort_proof = None
            self._aborts_sent.clear()
            self._conditional_abort = False
            self._home_instruction = False
            self.code_flow_ready = False
            self._last_replay = None
            self._steer_proven = False
            self._composite_turn_id = None
            self._need_replay = False
            self._uncertain_stop = False
            self._compaction_start = None
            if self.tools:
                self.tools.end_main()
            if client:
                await client.close()
        return False

    async def _publish_committed(self):
        if self._publish is None:
            return
        while True:
            messages, status = await self.thread.publication_batch(
                self._published_message
            )
            if not messages:
                break
            for value in messages:
                seq = value.pop("seq")
                await self._publish_view("message", value)
                self._published_message = seq
        if status and status["id"] != self._published_status:
            identity = status["id"]
            await self._publish_view("runner_status", status)
            self._published_status = identity

    async def _mutate(self, validated, headers):
        """Run one nm_write from the attached root's MCP binding, audited.

        The dispatched row commits before the effect, so a lost result is an
        unknown outcome, never a silent repeat.
        """
        client = self._client
        if not client or client.reader.done() or not self.tools.valid(headers):
            return {"error": "engine_unavailable"}
        session = (await self.thread.checkpoint())["session_id"]
        active = await self.thread.active()
        delivery = active.delivery_id if active else "unowned"
        id = uuid4().hex
        scope = (self.thread.conversation_id, session, delivery)

        def row(kind, summary, result=None):
            return lambda db: audit.record(
                db,
                id,
                kind,
                scope,
                tool=validated.name,
                summary=summary,
                revision=self.revision,
                result=result,
            )

        await self.thread._db(row("dispatched", validated.summary), write=True)
        if isinstance(validated, message_tool.Message):
            effect = partial(self._message, validated, active)
        elif isinstance(validated, tapback.React):
            effect = partial(self._reply_react, validated, active)
        elif isinstance(validated, watch_tools.WatchWrite):
            effect = partial(asyncio.to_thread, validated.run)
        elif isinstance(validated, personal_tools.PersonalWrite):
            channel = (
                active.channel
                if active and active.channel in ("web", "imessage")
                else "operator"
            )
            event_id = active.id if active else None
            effect = partial(
                asyncio.to_thread,
                validated.run,
                source_channel=channel,
                source_event_id=event_id,
            )
        elif isinstance(validated, fleet.FleetWrite):
            effect = partial(
                asyncio.to_thread, validated.run, active.id if active else None
            )
        elif isinstance(validated, improvement_tools.ImprovementWrite):
            effect = partial(asyncio.to_thread, validated.run, active)
        elif isinstance(validated, improvement_tools.ImprovementAsyncWrite):
            effect = partial(
                validated.run,
                active,
                self.memory,
                self.library,
                audit_id=id,
                code_engine=self.code_flow_ready,
            )
        else:
            effect = partial(
                asyncio.to_thread, self.tools.registry.execute_write, validated
            )
        return await audit.execute(
            effect,
            lambda result: self.thread._db(
                row(
                    "result", audit.result_summary(result, validated.read_after), result
                ),
                write=True,
            ),
        )

    async def _message(self, validated, active=None):
        """message: commit one outbox row (and its files) for the operator now.

        Refused, writing nothing, while the iMessage channel is off, for a
        `reply_to` that names no text event, or when any attachment fails its
        checks. The adapter sends it to its one verified direct chat."""
        if os.environ.get(message_tool.ENABLED_ENV) != "true":
            return {"error": "imessage_disabled"}
        params = validated.params
        if code := message_tool.text_refusal(params.text):
            return {"error": code}
        try:
            if params.reply_to is not None:
                await self.thread.check_reply_to(params.reply_to)
            event_id = active.id if active else None
            if params.attachments:
                await self.thread.check_message_attachments(
                    params.text,
                    attachment_count=len(params.attachments),
                    event_id=event_id,
                )
            files = []
            for item in params.attachments:
                files.append(await asyncio.to_thread(media.store, item))
            id = await self.thread.add_message(
                params.text, params.reply_to, files, event_id=event_id
            )
        except (ReplyRefused, improvements.ImprovementError) as exc:
            return {"error": exc.code}
        except media.Refused as exc:
            if exc.code == "outcome_unknown":
                return {"error": exc.code, "read_after": validated.read_after}
            return {"error": exc.code}
        if self._outbox_ready is not None:
            self._outbox_ready()
        return {"id": id, "attachments": len(files)}

    async def _reply_target(self, active, write):
        """Run one reply-target write (`reply.react`) on the active event; a
        ReplyRefused is the tool's error."""
        if active is None:
            return {"error": "no_active_event"}
        try:
            return await write(active.id)
        except ReplyRefused as exc:
            return {"error": exc.code}

    async def _reply_react(self, validated, active):
        """reply.react: bind a tapback to the active texted event. Its turn's
        projection sends it to the text that started the event."""
        reaction = validated.params.reaction

        async def write(event_id):
            item = await self.thread.add_reaction(event_id, reaction)
            return {"id": item, "reaction": reaction}

        return await self._reply_target(active, write)

    async def _publish_view(self, kind, value):
        try:
            await self._publish(self.thread.conversation_id, kind, value)
        except Exception:  # noqa: BLE001 - isolate exceptions from the injected sink
            # A local sink failure is not a wire or reconciliation failure.
            raise PublicationFailed("main-thread publication failed") from None

    async def _run_bound(self, client, stop):
        """Serve one attachment; True when the main thread moved to a new root."""
        self._live_turn = None
        session, restricted, attached = await self._create_or_resume(client)
        self._client = client
        await self._clear_budget(client, session, attached)
        settings_synced = False
        self.wake.clear()
        stream = None
        while True:
            self._discard_previous_frames(client)
            active, outcome = await self._reconcile_delivery(client)
            await self._reconcile_steers_before_replay(client, active)
            old_stream = stream
            stream, idle, chain_open, reconcile_again = await self._replay(
                client, session, old_stream
            )
            if reconcile_again:
                continue
            if not idle:
                await self._wait_for_turn(client, session, stream, old_stream, active)
                continue
            if chain_open:
                await self._wait_for_continuation(client, session, stream, old_stream)
                continue
            async with self._idle_write:
                if restricted and await self._rebind(session):
                    return True
                if not settings_synced:
                    if not await self._sync_settings(client, session):
                        continue
                    settings_synced = True
                    self.last_reconnect_at = now()
                    self.attached.set()
                if self._home_instruction:
                    # Idle, before the next event: it sees an approved prompt.
                    await improvements.activate_prompt(
                        client, session, emit_activity=automations.emit_activity_event
                    )
                    await self.library.refresh_catalogs(client, session)
                if self.code_flow_ready:
                    # Idle, before the next event: start approved code children.
                    await code_flow.spawn_pending(client, session)
                current = await self.thread.active()
                # Projection may have installed a fresh delivery for the same event.
                if current and (
                    not active or current.delivery_id != active.delivery_id
                ):
                    continue
                if await self._dispatch_next(client, session, outcome):
                    continue
            if stop.is_set() or await self._wait_while_idle(
                client, session, stream, old_stream, stop
            ):
                return False

    @staticmethod
    async def _init_project(client):
        # Idempotent: an existing project for the workspace is returned as is.
        try:
            result = await client.call(
                "project_init", directory=str(workspace_path(data_dir()))
            )
        except Rejected as exc:
            if exc.code != -32602:
                raise
            # For example inside_git_repository: the data dir must not be in Git.
            reason = exc.data.get("reason") if isinstance(exc.data, dict) else None
            if not isinstance(reason, str) or not re.fullmatch(r"[a-z_]{1,64}", reason):
                reason = "unknown"
            _LOG.warning("main thread project init refused: %s", reason)
            raise Unavailable("project init refused", "project_init_refused") from None
        if not isinstance(result.get("data", {}).get("project_id"), str):
            raise ThreadInvariant("invalid project init result")

    async def _rebind(self, session):
        """Leave a root that cannot offer the full toolset.

        zeta persists a session's tool lists and project at creation, and a
        resume can only narrow the lists, so the main thread moves to a new
        root once it is idle. Until then the old root keeps serving.
        """
        if not await self.thread.unbind_idle(session):
            return False
        _LOG.warning(
            "main thread rebind: session %s lacks the full toolset; "
            "creating a new root",
            session,
        )
        return True

    async def _sync_settings(self, client, session):
        provider = os.environ.get("NM_AGENT_PROVIDER", "codex")
        target = os.environ.get("NM_AGENT_MODEL") or DEFAULT_MODELS.get(provider)
        catalog = await client.call("model_catalog")
        if (
            not target
            or target not in catalog["models"]
            or catalog["providers"].get(target) != provider
        ):
            raise Unavailable(
                "configured model is not in the provider catalog",
                "provider_model_invalid",
            )
        wanted = {"model": target, "approval_mode": "allow"}
        current = await client.call("session_settings", session_id=session)
        if any(current.get(k) != v for k, v in wanted.items()):
            try:
                applied = await client.call(
                    "set_settings", session_id=session, **wanted
                )
            except Rejected as exc:
                if exc.code == -32004:
                    return False  # A notification turn won the idle race; replay it.
                if exc.code == -32000:
                    _LOG.warning(
                        "main thread settings require login for provider %s", provider
                    )
                    raise Unavailable(
                        "configured provider needs login", "provider_login_required"
                    ) from None
                raise
            if any(applied.get(k) != v for k, v in wanted.items()):
                raise ThreadInvariant("invalid settings result")
            _LOG.info(
                "main thread settings: model %s (%s), approvals allow",
                target,
                provider,
            )
        return await self._sync_relay_senders(client, session, current)

    async def _sync_relay_senders(self, client, session, current):
        """Trust exactly the configured relay senders (ZETA-559).

        The relay node address is never trusted (one-way trust), even when it
        is configured as a sender: a stored one goes with the normal replace.
        zeta keeps the set in the root's session metadata, so an equal set
        costs no call. The setter is standalone and needs an idle root. A
        change away from a trusted set clears it first, so a refused, failed,
        or interrupted set leaves the root trusting no sender until the next
        attachment tries the configured set again.
        """
        wanted = trusted_senders(os.environ.get(AGENT_NODES_ENV), relay_senders())
        stored = current.get("relay_assignment_senders")
        if stored == wanted:
            self.relay_senders = "set"
            return True
        try:
            if stored and wanted:
                # Clear first: an interruption between the calls leaves zeta
                # trusting no sender, never the old set.
                await self._set_relay_senders(client, session, [])
            warning = await self._set_relay_senders(client, session, wanted)
        except (Rejected, ThreadInvariant) as exc:
            if isinstance(exc, Rejected) and exc.code == -32004:
                return False  # A notification turn won the idle race; replay it.
            _LOG.warning("main thread relay senders refused; no sender is trusted")
            self.relay_senders = "refused"
            if isinstance(exc, Rejected) and exc.code == -32602:
                return True  # An invalid configured address: retry next attach.
            raise
        if warning:
            _LOG.warning("main thread relay senders: legacy relay trust was revoked")
        _LOG.info("main thread relay senders: %d", len(wanted))
        self.relay_senders = "set"
        return True

    @staticmethod
    async def _set_relay_senders(client, session, senders):
        """Replace the root's trusted senders; True when zeta revoked legacy trust."""
        applied = await client.call(
            "set_settings", session_id=session, relay_assignment_senders=senders
        )
        if applied.get("relay_assignment_senders") != senders:
            raise ThreadInvariant("invalid relay senders result")
        return isinstance(applied.get("warning"), str)

    @asynccontextmanager
    async def idle_controller(self):
        # Use the owner connection. A second controller is not attached to the
        # resident session, and cannot perform idle session writes there.
        async with self._idle_write:
            client = self._client
            if client is None or not self.attached.is_set():
                raise Unavailable("resident controller unavailable")
            if await self.thread.active():
                raise Problem(409, "turn_running", "A turn is already running.")
            yield client

    def _observe_limit(self, session, frame):
        # account_limit is live-only. Capture it before a history rejoin can
        # replace this stream, then match its turn ID to the durable terminal.
        if frame.get("session_id") != session:
            return
        event = frame.get("event")
        data = frame.get("data")
        if event == "turn_start":
            # Only a delivery's turn (no cause) holds on a limit. A notification
            # wake has no owner: zeta ends it with error subscription_limit and
            # keeps its notifications pending until the reset (ZETA-534).
            turn = data.get("turn_id") if isinstance(data, dict) else None
            owned = isinstance(data, dict) and (
                data.get("cause") is None
                or (
                    self._composite_turn_id is not None and data.get("cause") == "steer"
                )
            )
            self._live_turn = turn if owned and isinstance(turn, str) else None
        elif event in ("agent_end", "error", "turn_aborted"):
            error = frame.get("error")
            if (
                event == "error"
                and self._live_turn
                and isinstance(error, dict)
                and error.get("code") == "session_tree_budget_exhausted"
            ):
                # A legacy root budget the clear could not remove: the same
                # notice path as a provider limit, with no account to switch.
                self._usage_limits[self._live_turn] = UsageLimit(
                    accounts.budget_notice(data)
                )
            self._live_turn = None
        elif event == "account_limit" and self._live_turn and isinstance(data, dict):
            turn = self._live_turn
            self._usage_limits[turn] = UsageLimit(accounts.limit_notice(data))
            loop = asyncio.get_running_loop()
            self._hold_after[turn] = loop.time() + FAILOVER_GRACE_SECONDS
            if self._grace_timer is not None:
                self._grace_timer.cancel()
            # Wake the runner when the grace ends: no frame comes during a hold.
            self._grace_timer = loop.call_later(FAILOVER_GRACE_SECONDS, self.wake.set)
        elif (
            event == "account_failover" or (event in RUNNING_AGAIN and not self._held())
        ) and self._live_turn in self._hold_after:
            if frame.get("agent_instance_id") is not None or (
                isinstance(data, dict) and data.get("agent_instance_id") is not None
            ):
                return  # a child's frame says nothing about the root's hold
            # The root moved to another account, or its hold ended on the same
            # one within the grace: the turn goes on. Output after the grace
            # is too late: the runner has stopped the hold and owes its notice.
            self._usage_limits.pop(self._live_turn, None)
            self._hold_after.pop(self._live_turn, None)
            if self._grace_timer is not None:
                self._grace_timer.cancel()
                self._grace_timer = None

    async def _create_or_resume(self, client):
        checkpoint = await self.thread.checkpoint()
        session = checkpoint["session_id"]
        params = {}
        if self.tools:
            params["mcp_bindings"] = self.tools.begin_main(
                self.thread.conversation_id, self._mutate
            )
        operation = checkpoint["operation_id"]
        try:
            if session:
                client.observe_frame = lambda frame: self._observe_limit(session, frame)
                result = await client.call("resume", session_id=session, **params)
            else:
                if (
                    not isinstance(operation, str)
                    or not 1 <= len(operation.encode()) <= 128
                ):
                    raise ThreadInvariant("invalid root operation identity")
                await self._init_project(client)
                result = await client.call(
                    "new_session", operation_id=operation, **params
                )
        except Rejected as exc:
            code = exc.safe_code
            if not session and (exc.code, code) in {
                (-32005, "new_session_operation_conflict"),
                (-32005, "new_session_operation_collision"),
                (-32602, "new_session_operation_settings_too_large"),
            }:
                raise Unavailable("root creation refused", code) from None
            if (
                not session
                and (exc.code, code) == (-32004, "new_session_operation_in_progress")
                and exc.data.get("retryable") is True
            ):
                raise Unavailable("root creation must retry", code) from None
            raise
        identity = result.get("session", {}).get("session_id")
        if (
            not isinstance(identity, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identity)
            or (session and session != identity)
            or (not session and type(result.get("duplicate")) is not bool)
            or ("attached" in result and result["attached"] != "live_turn")
        ):
            raise Unavailable("invalid root attachment", "root_attachment_invalid")
        restricted = _lacks_full_toolset(result["session"])
        if not session:
            if restricted:
                # A new root inherits the home policy; it must offer every tool.
                # The next attempt, after a fix, must not get this root again.
                if not self._retired_restricted:
                    self._retired_restricted = True
                    await self.thread.retire_operation(operation)
                raise Unavailable(
                    "new root lacks the full toolset", "session_tools_restricted"
                )
            await self.thread.bind_session(operation, identity)
        if not session:
            client.observe_frame = lambda frame: self._observe_limit(identity, frame)
        return identity, restricted, result

    async def _clear_budget(self, client, session, attached):
        """Clear a session-tree budget zeta still keeps on the root (ZETA-577).

        The hosted agent has no limits of its own. One operation id per root
        is committed before the call; a retry reuses it (zeta returns the
        first result with duplicate true), and a new id is never used.
        """
        stored = await self.thread.budget_clear(session)
        if stored and stored["cleared_at"]:
            self.budget = "cleared"
            return
        if not _budget_active(attached):
            self.budget = "cleared" if stored else "none"
            return
        operation = await self.thread.begin_budget_clear(session)
        try:
            result = await client.call(
                "session_tree_budget_set",
                session_id=session,
                operation_id=operation,
                budget=None,
            )
        except Rejected as exc:
            if (exc.code, exc.safe_code) == (
                -32005,
                "session_tree_budget_not_configured",
            ):
                await self.thread.finish_budget_clear(session)
                self.budget = "none"
                return
            # The budget stays; the next attachment retries with the same id.
            _LOG.warning(
                "main thread budget clear refused code=%s reason=%s",
                exc.code,
                exc.safe_code,
            )
            self.budget = "failed"
            return
        if result.get("session_id") != session or result.get("state") != "cleared":
            _LOG.warning("main thread budget clear returned an unexpected state")
            self.budget = "failed"
            return
        await self.thread.finish_budget_clear(session)
        self.budget = "cleared"
        _LOG.info(
            "main thread budget cleared duplicate=%s", result.get("duplicate") is True
        )

    async def enqueue(self, event):
        receipt = await self.thread.enqueue(event)
        self.wake.set()
        return receipt

    def _discard_previous_frames(self, client):
        # The next authoritative snapshot replaces these frames, including any
        # committed terminal. Disconnects and unsupported approvals still block.
        if self._getter is not None and self._getter.done():
            getter, self._getter = self._getter, None
            MainThreadRunner._check_frame(getter.result())
        while not client.events.empty():
            MainThreadRunner._check_frame(client.events.get_nowait())

    @staticmethod
    def _check_frame(frame):
        if frame is None or frame.get("event") == "server_closing":
            raise Unavailable("subscription disconnected")

    async def _reconcile_delivery(self, client):
        active = await self.thread.active()
        if active is None:
            return None, None
        outcome = await self._delivery_status(client, active)
        if outcome == "delivered" and active.state == "dispatching":
            await self.thread.transition(active.id, "running")
            active = await self.thread.active()  # running: the send was acked
        if outcome == "unknown" and active.state == "running":
            raise ThreadInvariant("confirmed delivery disappeared")
        return active, outcome

    @staticmethod
    async def _steer_delivery_status(client, delivery_id) -> tuple[str, str | None]:
        result = await client.call("delivery_status", delivery_id=delivery_id)
        if result.get("delivery_id") != delivery_id:
            raise ThreadInvariant("unsupported steer delivery status")
        status = result.get("status")
        if status == "evicted":
            outcome = result.get("outcome")
            if outcome == "queued":
                return "queued", None
            if outcome == "delivered":
                return "delivered", None
            if outcome == "dropped":
                return "dropped", "evicted_dropped"
            raise ThreadInvariant("unsupported steer delivery status")
        if status == "queued":
            return "queued", None
        if status == "delivered":
            return "delivered", None
        if status == "dropped":
            reason = (
                result.get("reason")
                if isinstance(result.get("reason"), str)
                else "dropped"
            )
            return "dropped", reason
        if status == "unknown":
            return "unknown", "unknown"
        raise ThreadInvariant("unsupported steer delivery status")

    async def _reconcile_one_steer(self, client, steer) -> str:
        status, reason = await self._steer_delivery_status(client, steer.delivery_id)
        if status == "queued":
            if steer.state == "reserved":
                await self.thread.mark_steer_queued(steer.event_id)
        elif status == "delivered":
            await self.thread.settle_steer_delivered(steer.event_id)
        elif status in ("dropped", "unknown"):
            await self.thread.settle_steer_dropped(
                steer.event_id, status=status, reason=reason
            )
        return status

    async def _reconcile_steers_before_replay(self, client, active):
        if active is None:
            return
        steers = await self.thread.steers_for_head(active.id)
        for steer in steers:
            if steer.state in ("reserved", "queued"):
                await self._reconcile_one_steer(client, steer)
        sp = await self.thread.stop_plan(active.id)
        if sp and sp.requested_by and sp.awaiting_fallback_ids:
            for event_id in sp.awaiting_fallback_ids:
                await self.thread.cancel_stopped_steer(event_id, status="dropped")

    async def _reconcile_stop_steers(self, client, active, decision) -> bool:
        """Reconcile nonterminal and awaiting-fallback steers under a stopped head.

        Follows Design Section 5 strictly:
        1. Settle history-proven delivered steers into `joined`.
        2. Cancel already-dropped awaiting-fallback steers immediately.
        3. For any `reserved` steer, check `delivery_status` first.
        4. If any steer is `queued`, call no-param `clear_steering` BEFORE
           foreground abort, then check per-ID `delivery_status` for every
           remaining nonterminal steer (never infer from `cleared` count).
        Returns True when replay must be refreshed before aborting or finalizing.
        """
        need_replay = False
        for event_id in decision.settle_delivered_ids:
            await self.thread.settle_steer_delivered(event_id)
            need_replay = True
        for event_id in decision.cancel_awaiting_fallback_ids:
            await self.thread.cancel_stopped_steer(event_id, status="dropped")
            need_replay = True
        steers = await self.thread.steers_for_head(active.id)
        for steer in steers:
            if steer.state == "reserved":
                status = await self._reconcile_one_steer(client, steer)
                if status != "queued":
                    need_replay = True
        steers = await self.thread.steers_for_head(active.id)
        queued = [s for s in steers if s.state == "queued"]
        if queued:
            result = await client.call("clear_steering")
            cleared = result.get("cleared")
            if type(cleared) is not int or cleared < 0:
                raise Unavailable("invalid clear_steering reply")
            for steer in queued:
                status = await self._reconcile_one_steer(client, steer)
                if status in ("delivered", "queued"):
                    need_replay = True
        return need_replay

    @staticmethod
    async def _join(client, session):
        """Join history; retry a refused join on this connection first.

        A dropped controller can end the running turn, so a retryable read gap
        before any subscription exists is retried here. A gap after the join
        blocks as before: a second join would replace the live stream.
        """
        for delay in HISTORY_RETRY_DELAYS:
            try:
                return await client.call(
                    "session_history_and_subscribe", session_id=session
                )
            except Rejected as exc:
                if not _history_gap(exc):
                    raise
                _LOG.warning("main thread history unavailable; retrying the join")
                await asyncio.sleep(delay)
        return await client.call("session_history_and_subscribe", session_id=session)

    async def _replay(self, client, session, old_stream):
        try:
            joined = await self._join(client, session)
            stream, idle, frames = _replay_status(joined, old_stream)
            cursor = (await self.thread.checkpoint())["cursor"]
            rows = await self._history(client, session, joined, cursor=cursor)
        except Rejected as exc:
            if _history_gap(exc):
                raise Unavailable(
                    "active history unavailable", "history_state_unavailable"
                ) from None
            raise
        # Structured child completions only (head_sha, verdict), never text.
        finished = code_flow.completions(rows)
        if finished and await asyncio.to_thread(code_flow.capture, finished):
            self.code_kick.set()
        # A board-only child completion no longer wakes the root model: queue
        # one host event per child (deduped) before the cursor moves.
        for dedupe_key, payload in child_completions(rows):
            await self.thread.enqueue_host_event("child_completed", payload, dedupe_key)
        active = await self.thread.active()
        steers = await self.thread.steers_for_head(active.id) if active else ()
        replay = completed_turns(
            rows, cursor, active and active.delivery_id, idle, steers
        )
        if active and steers:
            by_delivery = {s.delivery_id: s for s in steers}
            changed = False
            for delivery_id in replay.delivered_steers:
                steer = by_delivery.get(delivery_id)
                if steer and steer.state in ("reserved", "queued"):
                    await self.thread.settle_steer_delivered(steer.event_id)
                    changed = True
            for delivery_id in replay.dropped_steers:
                steer = by_delivery.get(delivery_id)
                if steer and steer.state in ("reserved", "queued"):
                    await self.thread.settle_steer_dropped(
                        steer.event_id, status="dropped", reason="history_dropped"
                    )
                    changed = True
            if changed:
                steers = await self.thread.steers_for_head(active.id)
                replay = completed_turns(rows, cursor, active.delivery_id, idle, steers)
        sp = await self.thread.stop_plan(active.id) if active else None
        if active and sp and sp.requested_by:
            decision = plan_stop(
                head_delivery_id=active.delivery_id,
                steers=sp.steers,
                replay=replay,
                idle=idle,
                awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
                aborts_sent=self._aborts_sent,
            )
            if decision.cancel_awaiting_fallback_ids:
                for event_id in decision.cancel_awaiting_fallback_ids:
                    await self.thread.cancel_stopped_steer(event_id, status="dropped")
                sp = await self.thread.stop_plan(active.id)
                steers = sp.steers
                replay = completed_turns(rows, cursor, active.delivery_id, idle, steers)
                decision = plan_stop(
                    head_delivery_id=active.delivery_id,
                    steers=sp.steers,
                    replay=replay,
                    idle=idle,
                    awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
                    aborts_sent=self._aborts_sent,
                )
            if idle and not decision.ready_to_finalize:
                await self._reconcile_stop_steers(client, active, decision)
                after = await self.thread.steers_for_head(active.id)
                if any(s.state == "queued" for s in after):
                    raise Unavailable("steering remains queued after clear")
                return stream, idle, True, True
        self._last_replay = replay
        owner = replay.tail_owner
        foreground = _replay_foreground(active, owner, idle)
        self._steer_proven = bool(foreground and active.state == "running")
        self._composite_turn_id = (
            owner.turn_id
            if not idle and owner.kind == "delivery" and owner.continuation
            else None
        )
        self._uncertain_stop = False
        self._track_foreground(None, active, replay=foreground)
        # The open tail's committed thinking: the live reasoning ids go on from it.
        turn_id = (
            owner.turn_id
            if owner.kind == "wake" or (owner.kind == "delivery" and owner.continuation)
            else self._live_turn
            if owner.kind == "delivery"
            else None
        )
        self.reasoning.join(
            None if idle else turn_id,
            sum(isinstance(step, Reasoning) for step in owner.steps),
        )
        await self._deny_approvals(client, session, active, frames)
        turns = []
        pop_limits = []
        for comp in replay.turns:
            turn = comp.turn
            if turn.terminal == "interrupted" and (
                self._delivery_turn and self._delivery_turn[0] == turn.delivery_id
            ):
                # Its live reasoning ids used the served turn id: so do its rows.
                turn = replace(turn, id=self._delivery_turn[1])
            limit_ids = (turn.id, *comp.successor_turn_ids)
            if (
                active
                and turn.delivery_id == active.delivery_id
                and turn.terminal in ("error", "user_stop")
            ):
                # A held limit ends as user_stop: _abort_if_proven stopped it.
                limit = next(
                    (
                        self._usage_limits[tid]
                        for tid in limit_ids
                        if tid in self._usage_limits
                    ),
                    None,
                )
                turn = replace(turn, usage_limit=limit)
            turns.append(turn)
            pop_limits.extend(limit_ids)
        await self.thread.project(session, cursor, turns, replay.next_cursor)
        for tid in pop_limits:
            self._usage_limits.pop(tid, None)
            self._hold_after.pop(tid, None)
        for turn in turns:
            self.steps.committed(
                step_id(session, c.call_id) for c in turn.steps if isinstance(c, Call)
            )
        await self._publish_committed()
        return stream, idle, replay.chain_open, False

    async def _deny_approvals(self, client, session, active, frames):
        """There are no approvals: deny any request zeta still raises, audited.

        zeta asks only when its own rules require it (for example an ask rule
        it adds); the request fails closed and no card is shown.
        """
        delivery = active.delivery_id if active else "unowned"
        for frame in frames:
            request = frame.get("request_id")
            if not isinstance(request, str) or not 0 < len(request) <= 256:
                raise ThreadInvariant("invalid approval request identity")
            if frame.get("resolution_pending"):
                continue
            call = frame.get("tool_call")
            tool = call.get("name") if isinstance(call, dict) else None
            await self.thread._db(
                partial(
                    audit.record,
                    id=key(session, delivery, "approval", request),
                    kind="approval_denied",
                    scope=(self.thread.conversation_id, session, delivery),
                    tool=tool[:128] if isinstance(tool, str) else "unknown",
                    summary="Approval request denied: approvals are off",
                    revision=self.revision,
                    result="not_run",
                ),
                write=True,
            )
            try:
                result = await client.call("deny", request_id=request, scope="once")
            except Rejected as exc:
                if exc.code == -32006:
                    continue  # already resolved or reserved: zeta settles it
                raise
            if (
                result.get("accepted") is not True
                or result.get("request_id") != request
            ):
                raise Unavailable("invalid decision reply")

    async def _dispatch_next(self, client, session, outcome):
        current = await self.thread.active()
        if current and outcome != "unknown":
            raise ThreadInvariant("idle delivery has no durable terminal")
        if not current and await self._held_back():
            await self.thread.ready()
            return False
        event = current or await self.thread.claim_next()
        if event is None:
            await self.thread.ready()
            return False
        # A new claim must be checked just like an existing dispatching event.
        if not current and await self._delivery_status(client, event) != "unknown":
            raise ThreadInvariant("new delivery already exists")
        if await self.thread.abort_requested(event.id):
            await self.thread.transition(event.id, "cancelled", "cancelled_before_send")
        elif not event.text:
            await self.thread.transition(event.id, "failed", "invalid_delivery_text")
        else:
            try:
                envelope = host_context(event)
            except context.ContextError as exc:
                # Refused before send: zeta would reject it and deliver nothing.
                await self.thread.transition(event.id, "failed", exc.code)
            else:
                await self._send(client, session, event, envelope)
        await self.thread.ready()
        await self._publish_committed()
        return True

    async def _held_back(self):
        """True when `hold` asks to wait (a timer wakes the controller then),
        or when the queue it saw was empty: an event enqueued after that read
        wakes the controller, so `hold` always sees an event before its claim."""
        if self._hold is None:
            return False
        if self._hold_timer is not None:
            self._hold_timer.cancel()
            self._hold_timer = None
        queued = await self.thread.dispatch_queue()
        if not queued:
            return True
        delay = self._hold(queued)
        if delay <= 0:
            return False
        loop = asyncio.get_running_loop()
        self._hold_timer = loop.call_later(delay, self.wake.set)
        return True

    async def _send(self, client, session, event, envelope):
        result = await client.call(
            "send",
            session_id=session,
            delivery_id=event.delivery_id,
            text=event.text,
            host_context=envelope,
        )
        if result.get("accepted") is not True or result.get("session_id") != session:
            raise ThreadInvariant("invalid send result")
        await self.thread.transition(event.id, "running")

    @staticmethod
    async def _delivery_status(client, event):
        result = await client.call("delivery_status", delivery_id=event.delivery_id)
        status = result["status"]
        if status == "evicted":
            status = result["outcome"]
        if result["delivery_id"] != event.delivery_id or status not in (
            "unknown",
            "delivered",
        ):
            raise ThreadInvariant("unsupported delivery status")
        return status

    @staticmethod
    async def _history(client, session, joined, cursor=None):
        pages, seen = [], set()
        page = joined
        validator = joined["history_validator"]
        previous = None
        pending_cursor = False
        while True:
            rows = page["messages"]
            _track_history_identities(rows, seen)
            pages.append(rows)
            before = page["next_before"]
            if before is not None and (
                type(before) is not int
                or before < 0
                or (previous is not None and before >= previous)
            ):
                raise ThreadInvariant("invalid paging cursor")
            if cursor is not None and (
                pending_cursor or any(row["id"] == cursor for row in rows)
            ):
                retained = [row for p in reversed(pages) for row in p]
                if (
                    cursor_group_end(retained, cursor, complete=before is None)
                    is not None
                ):
                    return retained
                pending_cursor = True
            if before is None:
                break
            previous = before
            page = await client.call(
                "session_history",
                session_id=session,
                before=before,
                history_validator=validator,
            )
        return [row for page in reversed(pages) for row in page]

    async def _observe_live(self, session, frame):
        event = frame["event"]
        if event == "compaction_start" and frame.get("agent_instance_id") is None:
            self._compaction_start = (session, utc_now())
        elif event == "compaction_end" and frame.get("agent_instance_id") is None:
            await self._record_compaction(session, frame)
        elif event in ("agent_end", "error", "turn_aborted"):
            self._compaction_start = None

    async def _record_compaction(self, session, frame):
        started_at = (
            self._compaction_start[1]
            if self._compaction_start and self._compaction_start[0] == session
            else None
        )
        self._compaction_start = None
        data = frame.get("data")
        data = data if isinstance(data, dict) else {}
        try:
            await self.thread.record_compaction(
                session,
                started_at=started_at,
                token_count=data.get("token_count"),
                turn=data.get("turn"),
                cause=data.get("cause"),
                outcome=data.get("outcome"),
                request_tokens=data.get("request_tokens"),
            )
        except Exception as exc:  # noqa: BLE001 - compaction logging must never crash the frame loop
            _LOG.warning("failed to record compaction: %s", type(exc).__name__)

    async def _next_frame(self, client, stop=None):
        """The next server frame, or None after a local wake or `stop`.

        One get() task survives a wake, so no frame is lost; when a frame and a
        wake arrive together, the frame comes first and the wake stays set.
        """
        if self._getter is None:
            self._getter = asyncio.ensure_future(client.events.get())
        waiters = [asyncio.ensure_future(self.wake.wait())]
        if stop is not None:
            waiters.append(asyncio.ensure_future(stop.wait()))
        try:
            await asyncio.wait(
                (self._getter, *waiters), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for waiter in waiters:
                waiter.cancel()
        if not self._getter.done():
            return None
        getter, self._getter = self._getter, None
        frame = getter.result()
        MainThreadRunner._check_frame(frame)  # None is a disconnect, not a wake.
        return frame

    async def _next_live(self, client, session, stream, old_stream, seq, stop=None):
        """This stream's frame after `seq`, or None after a local wake or `stop`."""
        while True:
            frame = await self._next_frame(client, stop)
            if frame is None:
                return None
            if old_stream is not None and frame.get("stream_id") == old_stream:
                continue
            if frame["event"] == "replay_stream_ended":
                raise Unavailable("subscription ended")
            if frame.get("stream_id") is None and "seq" not in frame:
                continue  # controller events ahead of the first join
            _require_replay_frame(frame, session, stream, seq + 1)
            await self._observe_live(session, frame)
            return frame

    async def _wait_while_idle(self, client, session, stream, old_stream, stop):
        """Wait idle and attached. True when `stop` ends the run."""
        seq = 0
        while True:
            frame = await self._next_live(
                client, session, stream, old_stream, seq, stop
            )
            if frame is None:
                if stop.is_set():
                    return True
                self.wake.clear()
                return False
            if not _idle_compaction_frame(frame):
                # Any other frame of this stream can start a turn: replay it.
                return False
            # zeta's idle compaction (ZETA-602) is no turn: `_observe_live`
            # recorded it, and a replay could drop its end before the new join.
            seq = frame["seq"]

    async def _wait_for_continuation(self, client, session, stream, old_stream):
        """Wait while predecessor ended and an unread/unprojected mapped steer
        holds the logical composite chain open."""
        frame = await self._next_live(client, session, stream, old_stream, 0)
        if frame is None:
            self.wake.clear()

    def _track_foreground(self, frame, active, *, replay=False):
        """The one live-frame foreground tracker for a proven abort (D3).

        Called with frame=None at each join: `replay` is True when the replay
        owner proved the open tail is the active delivery. Live proof is the
        active delivery's user_message echo, then a turn_start with a null
        cause. A terminal or a wake turn_start ends either proof. Returns True
        when this frame proves the target.
        """
        if frame is None:
            self._abort_proof = "proven" if replay else None
            return replay
        event = frame["event"]
        if active is None:
            self._abort_proof = None
        elif event == "user_message" and frame.get("delivery_id") == active.delivery_id:
            self._abort_proof = self._abort_proof or "echo"
        elif event == "turn_start":
            data = frame.get("data")
            if not isinstance(data, dict) or data.get("cause") is not None:
                self._abort_proof = None
            elif self._abort_proof == "echo":
                self._abort_proof = "proven"
                # history has no turn_start of a delivery turn: an interrupted
                # one keys its reasoning rows by this id, as its live views did.
                turn = data.get("turn_id")
                if isinstance(turn, str):
                    self._delivery_turn = (active.delivery_id, turn)
                return True
        elif event in ("agent_end", "error", "turn_aborted"):
            self._abort_proof = None
        return False

    def _held(self):
        """True while the live delivery turn holds on a subscription limit.

        zeta holds a delivery's limited turn until the reset instead of ending
        it (a wake turn ends by itself and is never tracked here), unless it
        fails the root over to another account with room first: a limit counts
        as a hold only when no root `account_failover` came within
        FAILOVER_GRACE_SECONDS. The runner then stops the turn like a
        requested stop, and replay sends the usage notice.
        """
        turn = self._live_turn
        return (
            turn is not None
            and turn in self._usage_limits
            and self._hold_after.get(turn, 0) <= asyncio.get_running_loop().time()
        )

    async def _steer_if_proven(self, client, session, active):
        """Reserve and steer consecutive same-chat texts into a proven running
        iMessage head via pinned zeta `steer` (no host_context)."""
        if (
            active is None
            or active.state != "running"
            or active.channel != "imessage"
            or not self._steer_proven
            or self._abort_proof != "proven"
            or self._held()
            or active.delivery_id in self._aborts_sent
            or await self.thread.abort_requested(active.id)
        ):
            return
        while True:
            if self._held() or await self.thread.abort_requested(active.id):
                return
            # Reconcile any existing queued/reserved steer before reserving a
            # later text: if zeta dropped or evicted it, returning it to queued
            # first prevents a newer text from jumping ahead of it.
            for existing in await self.thread.steers_for_head(active.id):
                if existing.state in ("reserved", "queued"):
                    status = await self._reconcile_one_steer(client, existing)
                    if status in ("dropped", "unknown"):
                        return
            steer = await self.thread.reserve_steer(active.id)
            if steer is None:
                return
            text = await self.thread.steer_text(steer.event_id)
            try:
                result = await client.call(
                    "steer",
                    session_id=session,
                    delivery_id=steer.delivery_id,
                    text=text,
                )
            except Rejected as exc:
                if exc.code == -32602:
                    raise
                await self._reconcile_one_steer(client, steer)
                if exc.code == -32005:
                    self._need_replay = True
                return
            accepted = result.get("accepted")
            if accepted is True:
                if result.get("delivery_id") not in (None, steer.delivery_id):
                    raise ThreadInvariant("invalid steer result")
                await self.thread.mark_steer_queued(steer.event_id)
                continue
            if accepted is False and result.get("status") == "dropped":
                reason = (
                    result.get("reason")
                    if isinstance(result.get("reason"), str)
                    else "dropped"
                )
                await self.thread.settle_steer_dropped(
                    steer.event_id, status="dropped", reason=reason
                )
                return
            status = await self._reconcile_one_steer(client, steer)
            if status != "queued":
                return

    async def _abort_if_proven(self, client, active):
        """Send one foreground abort per delivery for a requested stop.

        With ABORT_EXPECTED negotiated, the abort names the proven foreground
        delivery (head.delivery_id for the predecessor, or a mapped opening
        steer.delivery_id for a steering continuation): zeta checks ownership
        and cancels in one step, so it never cancels another turn. When mapped
        steers exist under a durable stop, `clear_steering` and per-ID
        `delivery_status` reconciliation run before foreground abort, and
        uncertain continuation ownership fails closed without an unconditioned
        abort.

        Without ABORT_EXPECTED, only a proven predecessor target is aborted
        (D3). Children, tasks, and the reply route are unchanged. Session scope
        is never used.
        """
        if (
            active is None
            or not (
                active.state == "running"
                if self._conditional_abort
                else self._abort_proof == "proven"
            )
            or not (self._held() or await self.thread.abort_requested(active.id))
        ):
            return
        sp = await self.thread.stop_plan(active.id)
        if sp and sp.steers and sp.requested_by:
            if self._last_replay is None:
                self._need_replay = True
                return
            decision = plan_stop(
                head_delivery_id=active.delivery_id,
                steers=sp.steers,
                replay=self._last_replay,
                idle=False,
                awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
                aborts_sent=self._aborts_sent,
            )
            if (
                decision.settle_delivered_ids
                or decision.cancel_awaiting_fallback_ids
                or decision.status_check_delivery_ids
                or decision.need_clear_steering
            ):
                need_replay = await self._reconcile_stop_steers(
                    client, active, decision
                )
                if need_replay:
                    self._need_replay = True
                    return
                sp = await self.thread.stop_plan(active.id)
                decision = plan_stop(
                    head_delivery_id=active.delivery_id,
                    steers=sp.steers,
                    replay=self._last_replay,
                    idle=False,
                    awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
                    aborts_sent=self._aborts_sent,
                )
            if decision.running_owner == "uncertain":
                self._uncertain_stop = True
                return
            self._uncertain_stop = False
            target = decision.abort_delivery_id
            if target is None:
                return
            if decision.running_owner == "continuation" and not self._conditional_abort:
                self._uncertain_stop = True
                return
        else:
            target = active.delivery_id
            if self._last_replay is not None:
                owner = self._last_replay.tail_owner
                if owner.continuation and owner.owner_delivery_ids:
                    if not self._conditional_abort:
                        return
                    target = owner.owner_delivery_ids[0]
        if target in self._aborts_sent:
            return
        self._aborts_sent.add(target)
        condition = {"expected_delivery_id": target} if self._conditional_abort else {}
        result = await client.call("abort", scope="foreground", **condition)
        aborted = result.get("aborted")
        if type(aborted) is not bool or (
            "skipped" in result
            and (aborted or result["skipped"] not in ("no_turn", "other_turn"))
        ):
            raise Unavailable("invalid abort reply")

    def _frame_queued(self, client):
        return (
            self._getter is not None and self._getter.done()
        ) or not client.events.empty()

    async def _publish_live(self, session, stream, frame):
        """Ephemeral views of a running turn (D6); history decides the rows.

        A reasoning view goes first: a frame that ends a run of thinking sends
        the run's last text before the step or reply that follows it.
        """
        if self._publish is None:
            return
        if (
            frame.get("code_parent_id") is None
            and frame.get("agent_instance_id") is None
            and not (
                self._composite_turn_id is not None
                and frame.get("event") == "turn_start"
            )
        ):
            for view in self.reasoning.observe(session, frame):
                await self._publish_view("reasoning", view)
        live = {
            "assistant_delta": self._live_delta,
            "tool_start": self._live_tool,
            "tool_end": self._live_tool,
        }.get(frame["event"])
        if live is not None:
            await live(session, stream, frame)

    async def _live_delta(self, session, stream, frame):
        """Publish each reply increment, as Engine does, never a running total.

        A delta carries no message id, so the committed reply's id (its
        history row) is unknown while streaming: the view is keyed to the
        stream. Binding for S4A-2: a committed reply or the turn end clears
        that stream's partial.
        """
        delta = frame.get("delta")
        if frame.get("kind") != "assistant" or not isinstance(delta, str):
            return
        identity = key("main-delta", session, stream)
        for start in range(0, len(delta), DELTA_CHARS):
            increment = delta[start : start + DELTA_CHARS]
            await self._publish_view(
                "delta", {"message_key": identity, "text": increment}
            )

    async def _live_tool(self, session, _stream, frame):
        """A running or ended step with the fields of its committed row.

        History holds only top-level tool_use: no committed row would ever
        replace a nested code-mode call's or a child's card.
        """
        if (
            frame.get("code_parent_id") is not None
            or frame.get("agent_instance_id") is not None
        ):
            return
        try:
            call_id, name = tool_identity(frame)
        except ThreadInvariant:
            return  # history decides; a live view is only a hint
        status, result = "running", None
        if frame["event"] == "tool_end":
            result = frame.get("tool_result")
            try:
                status = tool_status(result)
            except ThreadInvariant, AttributeError:
                status, result = "error", None
        call = frame["tool_call"]
        step = Call(
            0,
            call_id,
            name,
            call.get("arguments", {}),
            call.get("arguments_truncated", False),
            status,
            result,
            frame.get("started_at"),
        )
        fields = self.steps.observe(step_id(session, call_id), step)
        await self._publish_view(
            "tool", tool_message(session, call_id, name, status, **fields)
        )

    async def _wait_for_turn(self, client, session, stream, old_stream, active):
        seq = 0
        # Frames that arrived after the join go through the tracker before
        # the first abort or steer, so a queued terminal ends the proof first.
        drained = False
        self._need_replay = False
        while True:
            if not drained and not self._frame_queued(client):
                drained = True
                await self._abort_if_proven(client, active)
                if self._need_replay:
                    return
                await self._steer_if_proven(client, session, active)
                if self._need_replay:
                    return
            frame = await self._next_live(client, session, stream, old_stream, seq)
            if frame is None:
                self.wake.clear()
                if drained:
                    await self._abort_if_proven(client, active)
                    if self._need_replay:
                        return
                    await self._steer_if_proven(client, session, active)
                    if self._need_replay:
                        return
                continue
            seq += 1
            event = frame["event"]
            proven = self._track_foreground(frame, active)
            await self._publish_live(session, stream, frame)
            # Replay denies an approval request (_deny_approvals).
            if event in ("agent_end", "error", "turn_aborted", "approval_request"):
                return
            if event == "delivery_status" or (
                self._uncertain_stop and event in ("user_message", "turn_start")
            ):
                return
            if (proven or self._held()) and drained:
                await self._abort_if_proven(client, active)
                if self._need_replay:
                    return
                if proven:
                    await self._steer_if_proven(client, session, active)
                    if self._need_replay:
                        return
