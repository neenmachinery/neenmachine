"""A root that cannot offer every zeta tool moves to a new root."""

import logging

import pytest
from nm_svc_agent.main_thread import MainThread
from test_native_agent_main_runner import (
    MainPeer,
    open_root,
    run_peer,
    runner_for,
    until_idle,
)
from test_native_agent_main_thread import inbound, rows

# The lists the pre-#429 home settings left in the resident root's meta.json.
OLD_ALLOW = ["nm__nm_query", "nm__nm_write", "nm__nm_describe"]
OLD_DENY = ["agent", "bash", "edit", "read", "write"]


class ToolPolicyPeer(MainPeer):
    """zeta snapshots home tool lists at creation; a resume never widens them."""

    def __init__(self):
        super().__init__()
        self.home_restricted = False
        self.session_restricted = False

    def apply(self, method, params):
        result = super().apply(method, params)
        if method in ("new_session", "resume") and "result" in result:
            created = method == "new_session" and not result["result"]["duplicate"]
            if created:
                if len(self.operations) > 1:
                    self.history = []  # a new root starts with no history
                self.session_restricted = self.home_restricted
            if self.session_restricted == "tools":
                result["result"]["session"].update(
                    tool_allow=OLD_ALLOW, tool_deny=OLD_DENY
                )
            elif self.session_restricted == "project":
                # No project: zeta registers neither relay nor inbox.
                result["result"]["session"]["project_id"] = None
        return result


@pytest.mark.parametrize("gap", ["tools", "project"])
def test_restricted_root_rebinds_once_and_delivers_each_event_once(
    tmp_path, caplog, gap
):
    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        old_operation = (await main.checkpoint())["operation_id"]
        peer.session_restricted = gap  # created by the old home settings
        web = await main.enqueue(inbound("web"))
        text = await main.enqueue(inbound("text", stamp=1, channel="imessage"))
        with caplog.at_level(logging.WARNING, "nm_svc_agent.zeta_client"):
            await runner_for(main, path).run(until_idle())
        calls = [method for method, _ in peer.calls]
        assert "new_session" in calls, "a restricted idle root must rebind"
        assert (
            calls.index("resume")
            < calls.index("project_init")
            < calls.index("new_session")
            < calls.index("send")
        )
        created = [p for m, p in peer.calls if m == "new_session"]
        assert len(created) == 1
        assert created[0]["operation_id"] != old_operation
        checkpoint = await main.checkpoint()
        assert checkpoint["operation_id"] == created[0]["operation_id"]
        assert checkpoint["session_id"] == "root" and checkpoint["block"] is None
        assert not peer.session_restricted
        assert peer.sends == [web.delivery_id, text.delivery_id]
        replies = rows("SELECT text FROM messages WHERE role='assistant'")
        assert [r["text"] for r in replies] == ["input web", "input text"]
        out = await main.next_outbound("imessage")
        assert out.event_id == text.id
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None
        assert [r.message for r in caplog.records].count(
            "main thread rebind: session root lacks the full toolset; "
            "creating a new root"
        ) == 1
        peer.calls.clear()
        await runner_for(main, path).run(until_idle())
        assert "new_session" not in [m for m, _ in peer.calls]

    run_peer(tmp_path, check, ToolPolicyPeer)


def test_restricted_root_keeps_serving_while_a_cause_can_route(tmp_path):
    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        operation = (await main.checkpoint())["operation_id"]
        peer.session_restricted = "tools"
        source = await main.enqueue(inbound("source", channel="imessage"))
        await main.cancel(source.id, channel="web", expect="queued")
        runner = runner_for(main, path)
        await runner.register_cause(
            source.id,
            work={"kind": "background_task", "id": "task-0123456789ab"},
            context={"data": "private"},
            ttl_seconds=600,
        )
        later = await main.enqueue(inbound("later", stamp=1))
        await runner.run(until_idle())
        assert "new_session" not in [m for m, _ in peer.calls]
        assert (await main.checkpoint())["operation_id"] == operation
        assert peer.sends == [later.delivery_id]
        assert [r["state"] for r in rows("SELECT state FROM main_thread_causes")] == [
            "accepted"
        ]

    run_peer(tmp_path, check, ToolPolicyPeer)


def test_new_root_with_a_tool_restriction_blocks_instead_of_binding(tmp_path):
    async def check(peer, path):
        peer.home_restricted = "tools"
        main = await MainThread.open()
        first = await main.enqueue(inbound("first"))
        await runner_for(main, path).run(until_idle())
        checkpoint = await main.checkpoint()
        assert checkpoint["block"] == "session_tools_restricted"
        assert checkpoint["session_id"] is None
        assert not peer.sends
        peer.home_restricted = False  # the home policy is fixed
        await runner_for(main, path).run(until_idle())
        checkpoint = await main.checkpoint()
        assert checkpoint["block"] is None and checkpoint["session_id"] == "root"
        assert peer.sends == [first.delivery_id]

    run_peer(tmp_path, check, ToolPolicyPeer)
