"""The memory review view (NM-260 R12): zeta reply parsing and refusal mapping."""

import asyncio
from contextlib import asynccontextmanager

import httpx2
import pytest
from fastapi import FastAPI
from nm_core.agent import FEATURES, MEMORY_FEATURES
from nm_svc_agent import memory as memory_module
from nm_svc_agent import zeta_view
from nm_svc_agent.main_api import router
from nm_svc_agent.memory import Memory, group, prompt_block
from nm_svc_agent.zeta_client import Client, Rejected

PROJECT = "p_" + "1" * 32
ENTRY = "m_" + "a" * 32
OTHER = "m_" + "b" * 32
VERSION = "c" * 32
REVISION = "d" * 64


def rendered(name, *ids):
    lines = [f"# {name}", "", "## Accepted", "", "_None._", "", "## Automatic", ""]
    return "\n".join([*lines, *(f"- `{i}` (seen 2026-12-18) text" for i in ids)])


def show(*ids):
    return {
        "project": {"id": PROJECT},
        "memory": {
            "digest": REVISION,
            "profile": "messaging",
            "kinds": [
                {
                    "key": "people",
                    "name": "People",
                    "rendered": rendered("People", *ids),
                },
                {"key": "threads", "name": "Threads", "rendered": rendered("Threads")},
            ],
        },
    }


def row(memory_id):
    return {
        "memory_id": memory_id,
        "kind": "legacy",  # zeta's state view before ZETA-543
        "automatic": True,
        "accepted": False,
        "summary": "Sam is a person.",
        "created_ns": 1_797_000_000_000_000_000,
        "updated_ns": 1_797_000_000_000_000_000,
        "source_session_id": "s1",
    }


class FakeZeta:
    """One controller connection; `replies` maps a method to a result or error."""

    check_hello = Client.check_hello

    def __init__(self, replies, features=(*FEATURES, *MEMORY_FEATURES)):
        self.replies = replies
        self.features = features
        self.calls = []
        self.closed = False

    async def call(self, method, **params):
        self.calls.append((method, params))
        if method == "hello":
            return {
                "protocol_version": "1.2",
                "instance_id": "i",
                "enforce_approvals": False,
                "default_approval_mode": "allow",
                "capabilities": {"features": list(self.features)},
            }
        if method == "list_projects":
            root = str(zeta_view.workspace_path(zeta_view.data_dir()))
            return {"projects": [{"id": PROJECT, "roots": [root]}]}
        reply = self.replies[method]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def close(self):
        self.closed = True


def rejected(number, **data):
    return Rejected({"code": number, "message": "owner text", "data": data})


@asynccontextmanager
async def mounted(monkeypatch, zeta, runner=None):
    async def connect(path):
        return zeta

    monkeypatch.setattr(Client, "connect", connect)
    app = FastAPI()
    app.include_router(router)
    app.state.memory = Memory(None, runner)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def change(client, op="accept", target=ENTRY, revision=REVISION):
    return client.post(
        "/agent/api/memory/changes",
        json={"op": op, "revision": revision, "target": target},
    )


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (
            rejected(
                -32009,
                code="stale_project_memory_revision",
                reason="stale_project_memory_revision",
            ),
            409,
            "memory_stale",
        ),
        (
            rejected(-32602, code="invalid_params", reason="secret_refused"),
            422,
            "secret_refused",
        ),
        (
            rejected(-32602, code="invalid_params", reason="operation_rejected"),
            409,
            "memory_rejected",
        ),
        (rejected(-32004, code="resource_busy"), 503, "memory_busy"),
        (rejected(-32000), 503, "engine_unavailable"),
    ],
)
def test_change_maps_zeta_refusals_to_typed_problems(monkeypatch, error, status, code):
    zeta = FakeZeta({"project_memory_update": error})

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await change(client)
        assert response.status_code == status
        body = response.json()
        assert body["code"] == code
        # zeta's own message text never reaches the reply.
        assert "owner text" not in response.text
        assert zeta.closed

    run(check())


def test_change_sends_the_cas_revision_and_returns_the_new_one(monkeypatch):
    new = "e" * 64
    zeta = FakeZeta({"project_memory_update": {"revision": new, "data": {"format": 2}}})

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            assert (await change(client, "resolve")).json() == {"revision": new}
            assert (await change(client, "undo", VERSION)).json() == {"revision": new}
            # undo names a log version, not an entry; a bad revision is refused here.
            assert (await change(client, "undo", ENTRY)).status_code == 422
            assert (await change(client, revision="x")).status_code == 422
        updates = [p for m, p in zeta.calls if m == "project_memory_update"]
        assert updates == [
            {
                "project_id": PROJECT,
                "revision": REVISION,
                "mutation": {"format": 2, "op": "resolve", "entry_ids": [ENTRY]},
            },
            {
                "project_id": PROJECT,
                "revision": REVISION,
                "mutation": {"format": 2, "op": "undo", "target": VERSION},
            },
        ]

    run(check())


def test_engine_without_memory_features_turns_the_view_off(monkeypatch):
    zeta = FakeZeta({}, features=(*FEATURES, "projects"))

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get("/agent/api/memory")
        assert response.status_code == 503
        assert response.json()["code"] == "memory_unsupported"

    run(check())


def test_overview_groups_entries_by_the_rendered_kind(monkeypatch):
    zeta = FakeZeta(
        {
            "project_show": show(ENTRY),
            "state_memory": {"items": [row(ENTRY), row(OTHER)], "next_cursor": None},
        }
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            body = (await client.get("/agent/api/memory")).json()
        assert body["revision"] == REVISION
        assert [k["key"] for k in body["kinds"]] == ["people", "threads"]
        assert [e["id"] for e in body["kinds"][0]["entries"]] == [ENTRY]
        assert body["kinds"][1]["entries"] == []
        # Not named by any rendered kind (zeta shortened it): kept, not dropped.
        assert [e["id"] for e in body["other"]] == [OTHER]
        assert body["other"][0]["created_at"].startswith("2026-")

    run(check())


def test_overview_refuses_a_malformed_reply_as_unavailable(monkeypatch):
    zeta = FakeZeta(
        {"project_show": show(), "state_memory": {"items": [{"summary": 1}]}}
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get("/agent/api/memory")
        assert response.status_code == 503
        assert response.json()["code"] == "engine_unavailable"

    run(check())


def test_group_reads_entry_ids_only_from_list_lines():
    memory = {
        "kinds": [
            {
                "key": "people",
                "rendered": f"# People\n- `{ENTRY}` (2026-12-18) see `{OTHER}`\n",
            }
        ]
    }
    kinds, other = group(memory, [row(ENTRY), row(OTHER)])
    assert [e["id"] for e in kinds[0]["entries"]] == [ENTRY]
    assert [e["id"] for e in other] == [OTHER]
    with pytest.raises(TypeError):
        group({"files": []}, [])


@pytest.mark.parametrize(
    ("component", "expected"),
    [
        ({"offset": 4, "length": 5}, "<mem>"),
        (None, None),
    ],
)
def test_prompt_block_uses_the_component_offsets(component, expected):
    session = {
        "system_prompt": "abc <mem> tail",
        "prompt_components": {} if component is None else {"project_memory": component},
    }
    assert prompt_block(session) == expected


@pytest.mark.parametrize(
    "component",
    [
        {"offset": 10, "length": 10},
        {"offset": -1, "length": 2},
        {"offset": "0", "length": 1},
    ],
)
def test_prompt_block_refuses_offsets_outside_the_prompt(component):
    with pytest.raises(ValueError):
        prompt_block(
            {
                "system_prompt": "short",
                "prompt_components": {"project_memory": component},
            }
        )


def test_prompt_reports_size_against_the_cap_from_the_resident_session(monkeypatch):
    prompt = "rules\n<zeta-project-memory>é</zeta-project-memory>\n"
    start = prompt.index("<")
    length = len(prompt) - start - 1

    class Thread:
        async def checkpoint(self):
            return {"session_id": "s1"}

    class Runner:
        thread = Thread()
        last_reconnect_at = "2026-12-18T10:00:00+00:00"

        @asynccontextmanager
        async def idle_controller(self):
            yield FakeZeta(
                {
                    "status": {
                        "session": {
                            "system_prompt": prompt,
                            "prompt_components": {
                                "project_memory": {"offset": start, "length": length}
                            },
                        }
                    }
                }
            )

    async def check():
        async with mounted(monkeypatch, FakeZeta({}), Runner()) as client:
            body = (await client.get("/agent/api/memory/prompt")).json()
        block = prompt[start : start + length]
        assert body == {
            "session_id": "s1",
            "block": block,
            "bytes": len(block.encode()),
            "cap": 32 * 1024,
            "last_resume_at": "2026-12-18T10:00:00+00:00",
        }
        assert body["bytes"] == len(block) + 1  # bytes, not characters

    run(check())


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("[memory]\nauto = true\n", True),
        ("[memory]\nauto = false\n", False),
        (None, None),
        ("[memory\nbad toml", None),
        ('[memory]\nauto = "true"\n', None),
    ],
)
def test_overview_reports_automatic_memory_setting(
    monkeypatch, tmp_path, content, expected
):
    monkeypatch.setattr(memory_module, "data_dir", lambda: tmp_path)
    if content is not None:
        settings = tmp_path / "agent" / "zeta" / "settings.toml"
        settings.parent.mkdir(parents=True)
        settings.write_text(content, "utf-8")
    zeta = FakeZeta(
        {
            "project_show": show(),
            "state_memory": {"items": [], "next_cursor": None},
        }
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            body = (await client.get("/agent/api/memory")).json()
        assert body["automatic"] is expected

    run(check())
