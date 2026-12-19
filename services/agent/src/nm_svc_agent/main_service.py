"""The main-thread service: the one object the HTTP app and channel adapters use.

It owns the resident runner and its reconnect backoff (D1), the web rolling
limit, the SSE fan-out of runner views and queue changes, status assembly, and
account and sign-in calls over a second controller.
"""

import asyncio
import json
import logging
import math
import random
import re
import sqlite3
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from nm_core.agent import ACCOUNT_PROVIDERS
from nm_core.db import DatabaseBusy

from . import accounts, context, mcp_servers
from .conversations import (
    _MESSAGES,
    EVENT_BLOCK,
    _Database,
    message,
    snippet_parts,
)
from .imessage import IMessageAdapter
from .main_thread import (
    ChannelEvent,
    MainThread,
    Presentation,
    Receipt,
    ThreadInvariant,
    _receipt,
)
from .zeta_client import (
    Client,
    MainThreadRunner,
    Problem,
    Rejected,
    Unavailable,
)

_LOG = logging.getLogger("nm_core.agent.main")

# D7: a transport block may clear on the next attempt; the web client retries.
TRANSPORT = ("stream_interrupted", "socket_unavailable", "engine_unavailable")
# These need an operator or a new UTC day: reconnect once a minute, not every 8 s.
SLOW = (
    "protocol_mismatch",
    "policy_mismatch",
    "mcp_unavailable",
    "z1_policy_mismatch",
    "tree_budget_exhausted",
    "reconciliation_invalid",
    "session_tools_restricted",
)
LIMITS = ("tree_budget_exhausted", "daily_event_limit")
ACCOUNT_DISCONNECTED = (
    Unavailable,
    Rejected,
    DatabaseBusy,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


BACKOFF_FLOOR, BACKOFF_CEILING, SLOW_PAUSE = 0.25, 8, 60
HEARTBEAT = 15  # seconds without a frame before an SSE comment
FRAMES = 1024  # retained SSE frames; an older cursor gets 410
POLL = 1  # queue re-read while work is queued or running
RATE_LIMIT, RATE_WINDOW = 20, 60
SNAPSHOT_MESSAGES = 200
WEB = Presentation(format="markdown", verbosity="normal")


def engine_unavailable(retryable):
    return Problem(
        503,
        "engine_unavailable",
        "The agent engine is unavailable.",
        metadata={"retryable": retryable},
    )


def _runner_status(block):
    if block is None:
        return {"state": "ready"}
    reset = None
    if block in LIMITS:
        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        reset = (today + timedelta(days=1)).isoformat()
    return {"state": "blocked", "cause": block, "reset_at": reset}


# Live views from the runner, mapped to the bodies the web decoder reads. The
# runner republishes a committed row with the same id; the client upserts it.
_VIEWS = {
    "message": lambda value: {"state": None, "context": None} | value,
    # Increments keyed by the reply's message id (S4A-1c); a committed message
    # from the assistant, or a queue frame without `active`, clears the partial.
    "delta": lambda value: {"message_key": value["message_key"], "text": value["text"]},
    "tool": lambda value: value["tool"],
    # A reasoning block's text, keyed by the id its committed row takes; it
    # extends the block's text, or replaces it when `replace`.
    "reasoning": lambda value: value,
    "usage_warning": lambda value: value,
}


def _recent(db, conversation):
    rows = db.execute(
        f"{_MESSAGES} WHERE m.conversation_id=? ORDER BY m.rowid DESC LIMIT ?",
        (conversation, SNAPSHOT_MESSAGES + 1),
    ).fetchall()
    messages = [_Database._message(row) for row in reversed(rows[:SNAPSHOT_MESSAGES])]
    return messages, len(rows) > SNAPSHOT_MESSAGES


def _search(db, conversation, q):
    terms = re.findall(r"[^\W_]+", q)
    if not terms:
        return []
    marker = uuid4().hex
    start, end = f"{marker}START", f"{marker}END"
    rows = db.execute(
        """SELECT m.id,m.role,snippet(message_text,0,?,?,'…',24) AS excerpt
        FROM message_text JOIN messages m ON m.rowid=message_text.rowid
        WHERE message_text MATCH ? AND m.conversation_id=? ORDER BY rank,m.id LIMIT 50""",
        (start, end, " ".join(f'"{term}"*' for term in terms), conversation),
    )
    return [
        {
            "message_id": row["id"],
            "role": row["role"],
            "snippet": snippet_parts(row["excerpt"][:8000], start, end),
        }
        for row in rows
    ]


async def _account_rpc(client, method, **params):
    """Map a refused account call to a safe problem (ported from Engine)."""
    try:
        return await client.call(method, **params)
    except Rejected as exc:
        if method == "login_complete" and exc.callback_reason:
            detail = (
                "This URL is from a different sign-in. Paste the URL from this attempt."
                if exc.callback_reason == "state_mismatch"
                else "Paste the full URL from the browser after sign-in."
            )
            raise Problem(422, exc.callback_reason, detail) from None
        invalid = (422, "invalid", "Invalid account or sign-in request.")
        running = (409, "turn_running", "A turn is already running.")
        busy = (409, "account_unavailable", "Account state is unavailable.")
        status, code, detail = {
            (-32602, None): invalid,
            (-32004, None): running,
            (-32005, "login_in_progress"): (
                409,
                "login_in_progress",
                "Sign-in is already pending.",
            ),
            (-32005, "login_not_pending"): (
                409,
                "login_not_pending",
                "This sign-in expired or is no longer pending. Start sign-in again.",
            ),
            (-32005, "login_callback_already_submitted"): (
                409,
                "login_callback_already_submitted",
                "The callback was already submitted.",
            ),
            (-32008, "account_lock_timeout"): (
                409,
                "account_lock_timeout",
                "The account is busy. Try again.",
            ),
            (-32005, None): busy,
        }.get(
            (exc.code, exc.safe_code),
            {-32602: invalid, -32004: running, -32005: busy}.get(
                exc.code,
                (503, "engine_unavailable", "The agent engine is unavailable."),
            ),
        )
        raise Problem(status, code, detail) from None


class MainThreadService:
    def __init__(self, thread: MainThread, path, floor, *, tools=None, revision=None):
        self.thread = thread
        self.path = path
        self.tools = tools
        self.revision = revision
        self.imessage = IMessageAdapter(self)
        self.runner = MainThreadRunner(
            thread,
            path,
            tools=tools,
            revision=revision,
            publish=self._publish,
            hold=self.imessage.dispatch_hold,
        )
        self._rate = deque()
        self._submit_lock = asyncio.Lock()
        # SSE frames (seq, kind, data); ids come from the shared durable block,
        # so a cursor from an earlier process is below `_retained`: 410.
        self._frames = deque(maxlen=FRAMES)
        self._seq = self._retained = floor
        self._ceiling = floor + EVENT_BLOCK
        self._emit_lock = asyncio.Lock()
        self._changed = asyncio.Event()
        self._nudged = asyncio.Event()
        self._status = self._queue = None
        self._account = None
        self._account_lock = asyncio.Lock()
        self._login_pending = False

    @classmethod
    async def open(cls, thread, path, *, tools=None, revision=None):
        floor = await asyncio.to_thread(_Database.reserve_events)
        return cls(thread, path, floor, tools=tools, revision=revision)

    # driver

    async def run(self, stop: asyncio.Event) -> None:
        """Keep the runner attached until `stop`, which ends it at once."""
        watcher = asyncio.create_task(self._watch())
        stopped = asyncio.create_task(stop.wait())
        pause = BACKOFF_FLOOR
        try:
            while not stop.is_set():
                attached = asyncio.create_task(self.runner.attached.wait())
                task = asyncio.create_task(self.runner.run(stop))
                try:
                    await asyncio.wait({task, stopped}, return_when="FIRST_COMPLETED")
                finally:
                    # run() returns only at an idle point; shutdown must not wait.
                    task.cancel()
                    attached.cancel()
                    results = await asyncio.gather(
                        task, attached, return_exceptions=True
                    )
                if stop.is_set():
                    return
                if isinstance(results[0], BaseException):
                    _LOG.error("main runner failed: %s", type(results[0]).__name__)
                if not attached.cancelled():
                    pause = BACKOFF_FLOOR
                try:
                    block = (await self.thread.checkpoint())["block"]
                except DatabaseBusy, sqlite3.Error:
                    _LOG.warning("main checkpoint unavailable; backing off")
                    block = None
                self._nudge()
                delay = (
                    SLOW_PAUSE if block in SLOW else random.uniform(pause / 2, pause)
                )
                pause = min(pause * 2, BACKOFF_CEILING)
                await asyncio.wait({stopped}, timeout=delay)
        finally:
            for child in (watcher, stopped):
                child.cancel()
            await asyncio.gather(watcher, stopped, return_exceptions=True)
            async with self._account_lock:
                await self._close_account()

    # channel input

    async def enqueue(self, event: ChannelEvent) -> Receipt:
        """Adapter entry. Raises Unavailable when nothing could be admitted."""
        receipt = await self.runner.enqueue(event)
        self._nudge()
        return receipt

    async def note(self, id, text) -> bool:
        """Add one host notice row to the main transcript and show it live.

        True when the row is new; a repeat with the same id adds nothing."""
        conversation = self.thread.conversation_id
        value = message(id, "notice", text)

        def write(db):
            if db.execute("SELECT 1 FROM messages WHERE id=?", (id,)).fetchone():
                return False
            _Database._put(db, conversation, value)
            return True

        if not await self.thread._db(write, write=True):
            return False
        await self._publish(conversation, "message", value)
        return True

    async def submit_web(self, text, delivery_id, actor, context_ref) -> dict:
        """Admit one web message; the same delivery id returns the same receipt."""
        async with self._submit_lock:
            try:
                return await self._submit_web(text, delivery_id, actor, context_ref)
            except DatabaseBusy:
                raise engine_unavailable(True) from None
            except Rejected, ThreadInvariant, sqlite3.Error:
                raise engine_unavailable(False) from None

    async def _submit_web(self, text, delivery_id, actor, context_ref):
        route = ("web", "web", delivery_id)
        receipt = await self.thread._db(lambda db: _receipt(db, route))
        if receipt is None:
            rate, wait = self._rate_snapshot(actor)
            if wait:
                raise Problem(
                    429,
                    "rate_limited",
                    "Wait before sending another message.",
                    metadata={"retryable": True},
                    retry_after=rate["retry_after_seconds"],
                )
            page = None
            if context_ref is not None:
                page = await asyncio.to_thread(
                    context.resolve, self.tools.manifests, context_ref
                )
            event = ChannelEvent(
                channel="web",
                external_thread="web",
                external_message_id=delivery_id,
                sent_at=datetime.now(UTC),
                text=text,
                presentation=WEB,
                context=page,
            )
            try:
                receipt = await self.enqueue(event)
            except Unavailable as exc:
                raise engine_unavailable(exc.cause in TRANSPORT) from None
            if receipt.state == "accepted":
                self._rate.append((time.monotonic(), actor))
        state = await self.thread.queue()
        position = next(
            (i["position"] - 1 for i in state["queue"] if i["event_id"] == receipt.id),
            None,
        )
        return {
            "event_id": receipt.id,
            "state": receipt.state,
            "position": position,
            "reason": receipt.reason,
        }

    def _rate_snapshot(self, actor):
        at = time.monotonic()
        while self._rate and self._rate[0][0] <= at - RATE_WINDOW:
            self._rate.popleft()
        entries = [stamp for stamp, identity in self._rate if identity == actor]
        wait = (
            max(0, entries[0] + RATE_WINDOW - at) if len(entries) >= RATE_LIMIT else 0
        )
        return {
            "used": len(entries),
            "limit": RATE_LIMIT,
            "window_seconds": RATE_WINDOW,
            "retry_after_seconds": math.ceil(wait),
        }, wait

    # stop scope (Q5): the caller names its channel; web may stop any event

    async def cancel(self, event_id, *, channel, external_thread=None) -> bool:
        return await self._stop(event_id, channel, external_thread, "queued")

    async def abort(self, event_id, *, channel, external_thread=None) -> bool:
        return await self._stop(event_id, channel, external_thread, "running")

    async def _stop(self, event_id, channel, external_thread, expect):
        try:
            return await self.runner.cancel(
                event_id,
                channel=channel,
                external_thread=external_thread,
                expect=expect,
            )
        except DatabaseBusy:
            raise engine_unavailable(True) from None
        finally:
            self._nudge()

    # reads

    async def snapshot(self) -> dict:
        # Capture first: a frame emitted during the reads is replayed, not skipped.
        cursor = self._seq
        conversation = self.thread.conversation_id
        messages, has_older = await self.thread._db(
            lambda db: _recent(db, conversation)
        )
        return {
            "conversation_id": conversation,
            "last_event_id": cursor,
            "messages": messages,
            "has_older": has_older,
            "warnings": await self.thread.warnings(),
            "status": await self._current_status(),
            "stopped_from_web": await self.thread.last_web_stop(),
            **await self.thread.queue(),
        }

    async def search(self, q):
        conversation = self.thread.conversation_id
        return await self.thread._db(lambda db: _search(db, conversation, q))

    async def step_detail(self, message_id):
        """A main-thread step's redacted detail, or None for any other row.

        A call that runs, or ended but has not committed, answers from the
        runner's live frames.
        """
        conversation = self.thread.conversation_id
        # Read the live map first: the commit clears it, so a later read can
        # miss a call that committed while the database was read.
        live = self.runner.steps.detail(message_id)
        row = await self.thread._db(
            lambda db: db.execute(
                """SELECT d.detail FROM message_detail d JOIN messages m ON m.id=d.message_id
                WHERE d.message_id=? AND m.conversation_id=?""",
                (message_id, conversation),
            ).fetchone()
        )
        found = row[0] if row else live
        return json.loads(found) if found else None

    async def history(self):
        """Legacy conversations, read-only. The main conversation is never listed."""
        db = _Database()
        rows = [
            *await asyncio.to_thread(db.summaries, False, None),
            *await asyncio.to_thread(db.summaries, True, None),
        ]
        rows.sort(key=lambda row: (row["updated_at"], row["id"]), reverse=True)
        return [row for row in rows if row["id"] != self.thread.conversation_id]

    async def history_detail(self, id):
        if id == self.thread.conversation_id:
            return None
        return await asyncio.to_thread(_Database().detail, id)

    async def history_audit(self, id):
        if id == self.thread.conversation_id or not await asyncio.to_thread(
            _Database().row, id
        ):
            return None
        return await asyncio.to_thread(_Database.audit, id)

    async def status(self, actor) -> dict:
        status = await self._current_status()
        connection = self.runner.connection_status()
        connected = connection.pop("connected")
        block = status.get("cause")
        ready = connected and (block is None or block in LIMITS)
        second = self._account is not None and not self._account.reader.done()
        return {
            **connection,
            "engine": "ready" if ready else "unavailable",
            "degraded_cause": None if ready else block,
            "status": status,
            "zeta_revision": self.revision,
            "channels": {"imessage": self.imessage.status()},
            "resident": {
                "controllers": int(connected) + int(second),
                "controller_limit": 2,
                "sessions": int(connected),
                "session_limit": 1,
            },
            "limits": {
                "rate": self._rate_snapshot(actor)[0],
                "daily": await self.thread.daily_usage(),
            },
        }

    async def _current_status(self):
        block = (await self.thread.checkpoint())["block"]
        if block is None and not self.runner.connection_status()["connected"]:
            block = "engine_unavailable"
        return _runner_status(block)

    # SSE fan-out

    def events(self, after: int) -> AsyncIterator[str]:
        """Frames after `after`. A cursor this process cannot resume is 410."""
        if not self._retained <= after <= self._seq:
            raise Problem(
                410, "cursor_expired", "Read a fresh snapshot of the main thread."
            )
        return self._stream(after)

    async def _stream(self, after):
        while True:
            changed = self._changed
            if after < self._retained:
                return  # frames were dropped behind a slow reader; resuming is 410
            batch = [frame for frame in self._frames if frame[0] > after]
            for seq, kind, data in batch:
                after = seq
                yield f"id: {seq}\nevent: {kind}\ndata: {json.dumps(data)}\n\n"
            if not batch:
                try:
                    await asyncio.wait_for(changed.wait(), HEARTBEAT)
                except TimeoutError:
                    yield ": heartbeat\n\n"

    async def _emit(self, kind, data):
        async with self._emit_lock:
            if self._seq == self._ceiling:
                self._seq = await asyncio.to_thread(_Database.reserve_events)
                self._ceiling = self._seq + EVENT_BLOCK
            self._seq += 1
            if len(self._frames) == FRAMES:
                self._retained = self._frames[0][0]
            self._frames.append((self._seq, kind, data))
            self._changed.set()
            self._changed = asyncio.Event()

    async def _publish(self, _conversation, kind, value):
        # The runner's own status view only says the durable block changed.
        if kind != "runner_status":
            await self._emit(kind, _VIEWS[kind](value))
        self._nudge()

    def _nudge(self):
        self._nudged.set()
        self._nudged = asyncio.Event()

    async def _watch(self):
        while True:
            nudged = self._nudged
            try:
                await self._refresh()
            except Exception as exc:  # noqa: BLE001 - keep the watcher running
                _LOG.warning("main queue refresh failed: %s", type(exc).__name__)
                await asyncio.sleep(POLL)
                continue
            busy = self._queue is None or self._queue["queue"] or self._queue["active"]
            try:
                await asyncio.wait_for(nudged.wait(), POLL if busy else None)
            except TimeoutError:
                pass

    async def _refresh(self):
        """Emit `runner_status` and `queue` frames when either changed."""
        status = await self._current_status()
        if status != self._status:
            await self._emit("runner_status", status)
            self._status = status
        state = await self.thread.queue()
        if state == self._queue:
            return
        previous = self._queue
        present = {
            item["event_id"] for item in (state["active"], *state["queue"]) if item
        }
        ended = []
        if previous:
            for item in (previous["active"], *previous["queue"]):
                if item is None or item["event_id"] in present:
                    continue
                row = await self.thread.ended(item["event_id"])
                # A queued event cancelled before send never left `active`.
                if row and (
                    item is previous["active"]
                    or row["reason"] != "cancelled_before_send"
                ):
                    ended.append(row)
        for row in ended or [None]:
            await self._emit("queue", {**state, "ended": row})
        self._queue = state

    # home-level account catalog and sign-in use a separate connection

    @asynccontextmanager
    async def _controller(self):
        # A sign-in callback must reach the controller that started it, so the
        # controller stays open while a sign-in is pending, and closes after.
        async with self._account_lock:
            client = self._account
            if client is None or client.reader.done():
                await self._close_account()
                client = await Client.connect(self.path)
                try:
                    # Requests the account callback and context features.
                    await client.account_hello()
                except BaseException:
                    await client.close()
                    raise
                self._account = client
            try:
                yield client
            finally:
                if not self._login_pending:
                    await self._close_account()

    async def _close_account(self):
        client, self._account = self._account, None
        if client is not None:
            self._login_pending = False
            await client.close()

    async def _catalog(self, client, resident):
        result = await _account_rpc(client, "account_list")
        revision = result.get("revision")
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise engine_unavailable(True)
        return revision, accounts.catalog(result["data"]["accounts"], resident)

    async def _resident(self):
        session = (await self.thread.checkpoint())["session_id"]
        return session, self.thread.conversation_id if session else None

    async def accounts(self):
        _, resident = await self._resident()
        try:
            async with self._controller() as client:
                revision, catalog = await self._catalog(client, resident)
                result = await _account_rpc(client, "login_providers")
                return {
                    "revision": revision,
                    "resident_conversation_id": resident,
                    "login_callback": accounts.CALLBACK in client.capabilities,
                    "accounts": catalog,
                    "providers": [
                        {
                            "id": row["provider"],
                            "credentials_present": row.get("credentials_present")
                            is True,
                        }
                        for row in result["providers"]
                        if row.get("provider") in ACCOUNT_PROVIDERS
                    ],
                }
        except ACCOUNT_DISCONNECTED:
            raise engine_unavailable(True) from None

    async def account_action(self, action, account=None):
        session, resident = await self._resident()
        if session is None:
            raise Problem(
                409, "session_unbound", "The main thread has no engine session yet."
            )
        if await self.thread.active():
            raise Problem(409, "turn_running", "A turn is already running.")
        params = {"session_id": session}
        if account is not None:
            params["account"] = account
        try:
            async with self.runner.idle_controller() as client:
                result = await _account_rpc(client, action, **params)
                if action == "account_refresh":
                    return {"accounts": accounts.catalog(result["accounts"], resident)}
                _, catalog = await self._catalog(client, resident)
        except ACCOUNT_DISCONNECTED:
            raise engine_unavailable(True) from None
        reply = {"account": account, "accounts": catalog}
        if action == "account_switch":
            return {**reply, "replay": False}
        return {**reply, "message": "Account removed from this zeta installation."}

    async def login(self, action, provider, **params):
        try:
            async with self._controller() as client:
                if (
                    action == "login_complete"
                    and accounts.CALLBACK not in client.capabilities
                ):
                    raise Problem(
                        409,
                        "login_callback_unsupported",
                        "Open the sign-in link in a browser on the agent host.",
                    )
                result = await _account_rpc(client, action, provider=provider, **params)
                if action == "login_complete":
                    if result.get("state") != "pending":
                        raise engine_unavailable(True)
                    return {"state": "pending"}
                state = accounts.login_state(
                    result, starting=provider if action == "login_start" else None
                )
                self._login_pending = (
                    action != "login_cancel" and state["state"] == "pending"
                )
                return state
        except ACCOUNT_DISCONNECTED:
            async with self._account_lock:
                await self._close_account()
            raise engine_unavailable(True) from None

    # MCP servers (NM-260) use the account controller: home-level, no session.

    @asynccontextmanager
    async def _mcp(self):
        try:
            async with self._controller() as client:
                yield client
        except ACCOUNT_DISCONNECTED:
            raise engine_unavailable(True) from None

    @staticmethod
    async def _mcp_list(client):
        return mcp_servers.listing(
            await mcp_servers.rpc(client, "mcp_server_list", scope=mcp_servers.SCOPE)
        )

    async def mcp_list(self):
        async with self._mcp() as client:
            return await self._mcp_list(client)

    async def mcp_write(self, method, revision, mutation):
        """One compare-and-set write, then the list and who must restart."""
        session = (await self.thread.checkpoint())["session_id"]
        async with self._mcp() as client:
            result = await mcp_servers.rpc(
                client, method, revision=revision, mutation=mutation
            )
            reply = await self._mcp_list(client)
        self.runner.refresh_tools()
        return {**reply, "restart": mcp_servers.restart(result, session)}

    async def mcp_test(self, name, revision):
        async with self._mcp() as client:
            result = await mcp_servers.rpc(
                client,
                "mcp_server_test",
                deadline=mcp_servers.TEST_DEADLINE,
                name=name,
                scope=mcp_servers.SCOPE,
                revision=revision,
            )
        return mcp_servers.test_result(result)

    async def mcp_logout(self, name, revision):
        async with self._mcp() as client:
            await mcp_servers.rpc(
                client,
                "mcp_auth_logout",
                name=name,
                scope=mcp_servers.SCOPE,
                revision=revision,
            )
            reply = await self._mcp_list(client)
        self.runner.refresh_tools()
        return reply
