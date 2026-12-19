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


def row(memory_id, kind="people"):
    return {
        "memory_id": memory_id,
        "kind": kind,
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


def test_overview_groups_entries_by_real_kind(monkeypatch):
    zeta = FakeZeta(
        {
            "project_show": show(),
            "state_memory": {
                "items": [row(ENTRY, "people"), row(OTHER, "legacy")],
                "next_cursor": None,
            },
        }
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            body = (await client.get("/agent/api/memory")).json()
        assert body["revision"] == REVISION
        assert [k["key"] for k in body["kinds"]] == ["people", "threads"]
        assert body["kinds"][0]["description"]
        assert body["kinds"][1]["description"]
        assert [e["id"] for e in body["kinds"][0]["entries"]] == [ENTRY]
        assert body["kinds"][0]["entries"][0]["kind"] == "people"
        assert body["kinds"][1]["entries"] == []
        # Whole-kind set documents still report `legacy` and stay in `other`.
        assert [e["id"] for e in body["other"]] == [OTHER]
        assert body["other"][0]["kind"] == "legacy"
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


def test_group_uses_state_kind_and_keeps_legacy_documents_in_other():
    memory = {
        "kinds": [
            {"key": "decisions", "name": "Decisions", "rendered": "# Decisions\n"},
            {"key": "people", "name": "People", "rendered": "# People\n"},
        ]
    }
    kinds, other = group(
        memory,
        [row(ENTRY, "decision"), row("m_" + "9" * 32, "people"), row(OTHER, "legacy")],
    )
    assert [e["id"] for e in kinds[0]["entries"]] == [ENTRY]
    assert kinds[0]["entries"][0]["kind"] == "decisions"
    assert [e["id"] for e in kinds[1]["entries"]] == ["m_" + "9" * 32]
    assert kinds[1]["description"]
    assert [e["id"] for e in other] == [OTHER]
    assert other[0]["kind"] == "legacy"
    with pytest.raises(TypeError):
        group({"files": []}, [])


def test_update_and_add_validate_input_and_return_revision_and_entry_id(monkeypatch):
    new_rev = "e" * 64
    created_id = "m_" + "f" * 32

    async def check():
        zeta = FakeZeta(
            {
                "project_show": show(),
                "project_memory_update": {
                    "revision": new_rev,
                    "data": {"format": 2, "version_id": VERSION},
                },
                "project_memory_log": {
                    "version": {"after_entries": [{"id": created_id}]}
                },
            }
        )
        async with mounted(monkeypatch, zeta) as client:
            added = await client.post(
                "/agent/api/memory/changes",
                json={
                    "op": "add",
                    "revision": REVISION,
                    "kind": "people",
                    "content": "Sam prefers tea.\r\nNot coffee.",
                },
            )
            assert added.status_code == 200
            assert added.json() == {"revision": new_rev, "entry_id": created_id}

            zeta.replies["project_memory_log"] = {
                "version": {"after_entries": [{"id": ENTRY}]}
            }
            updated = await client.post(
                "/agent/api/memory/changes",
                json={
                    "op": "update",
                    "revision": new_rev,
                    "target": ENTRY,
                    "content": "Sam prefers green tea.",
                },
            )
            assert updated.status_code == 200
            assert updated.json() == {"revision": new_rev, "entry_id": ENTRY}

            # Validation refusals: blank, control chars, over-cap, unknown kind, bad shapes.
            blank = await client.post(
                "/agent/api/memory/changes",
                json={
                    "op": "add",
                    "revision": REVISION,
                    "kind": "people",
                    "content": "   \n\t ",
                },
            )
            assert blank.status_code == 422
            assert blank.json()["code"] == "content_blank"

            ctrl = await client.post(
                "/agent/api/memory/changes",
                json={
                    "op": "update",
                    "revision": REVISION,
                    "target": ENTRY,
                    "content": "bad\x00text",
                },
            )
            assert ctrl.status_code == 422
            assert ctrl.json()["code"] == "invalid"

            too_long = await client.post(
                "/agent/api/memory/changes",
                json={
                    "op": "update",
                    "revision": REVISION,
                    "target": ENTRY,
                    "content": "a" * (memory_module.MAX_CONTENT_BYTES + 1),
                },
            )
            assert too_long.status_code == 422
            assert too_long.json()["code"] == "content_too_long"

            bad_kind = await client.post(
                "/agent/api/memory/changes",
                json={
                    "op": "add",
                    "revision": REVISION,
                    "kind": "bogus",
                    "content": "valid text",
                },
            )
            assert bad_kind.status_code == 422
            assert bad_kind.json()["code"] == "invalid_kind"
            assert "bogus" not in bad_kind.text

            for bad_payload in (
                {
                    "op": "add",
                    "revision": REVISION,
                    "kind": "../people",
                    "content": "x",
                },
                {
                    "op": "add",
                    "revision": REVISION,
                    "kind": "people",
                    "target": ENTRY,
                    "content": "x",
                },
                {
                    "op": "update",
                    "revision": REVISION,
                    "target": ENTRY,
                    "kind": "people",
                    "content": "x",
                },
                {"op": "update", "revision": REVISION, "target": ENTRY},
            ):
                bad = await client.post("/agent/api/memory/changes", json=bad_payload)
                assert bad.status_code == 422

        updates = [p for m, p in zeta.calls if m == "project_memory_update"]
        assert updates == [
            {
                "project_id": PROJECT,
                "revision": REVISION,
                "mutation": {
                    "format": 2,
                    "op": "add",
                    "kind": "people",
                    "content": "Sam prefers tea.\nNot coffee.",
                },
            },
            {
                "project_id": PROJECT,
                "revision": new_rev,
                "mutation": {
                    "format": 2,
                    "op": "update",
                    "target": ENTRY,
                    "content": "Sam prefers green tea.",
                },
            },
        ]

    run(check())


@pytest.mark.parametrize(
    ("payload", "error", "status", "code"),
    [
        (
            {
                "op": "update",
                "revision": REVISION,
                "target": ENTRY,
                "content": "revised text",
            },
            rejected(
                -32009,
                code="stale_project_memory_revision",
                reason="stale_project_memory_revision",
            ),
            409,
            "memory_stale",
        ),
        (
            {
                "op": "add",
                "revision": REVISION,
                "kind": "people",
                "content": "new text",
            },
            rejected(
                -32009,
                code="stale_project_memory_revision",
                reason="stale_project_memory_revision",
            ),
            409,
            "memory_stale",
        ),
        (
            {
                "op": "update",
                "revision": REVISION,
                "target": ENTRY,
                "content": "revised text",
            },
            rejected(-32602, code="invalid_params", reason="secret_refused"),
            422,
            "secret_refused",
        ),
        (
            {
                "op": "update",
                "revision": REVISION,
                "target": ENTRY,
                "content": "revised text",
            },
            rejected(-32602, code="invalid_params", reason="operation_rejected"),
            409,
            "memory_rejected",
        ),
    ],
)
def test_update_and_add_cas_conflict_and_refusal_mapping(
    monkeypatch, payload, error, status, code
):
    zeta = FakeZeta({"project_show": show(), "project_memory_update": error})

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.post("/agent/api/memory/changes", json=payload)
        assert response.status_code == status
        assert response.json()["code"] == code
        assert "owner text" not in response.text
        assert zeta.closed

    run(check())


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
