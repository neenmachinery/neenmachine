import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime
from hashlib import sha256
from threading import Event
from uuid import uuid4

import httpx2
import nm_core.db
import pytest
from nm_core.db import connect
from nm_svc_relay import store as storage
from nm_svc_relay import stream as transport
from nm_svc_relay.app import MAX_REQUEST, create_app

pytestmark = pytest.mark.anyio
API = "/relay/api"
ADMIN = {"tailscale-user-login": "operator"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    now = 1_700_000_000

    def __call__(self):
        return self.now


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_RELAY_ADMIN_LOGIN", "operator")
    monkeypatch.delenv("NM_ALLOWED_LOGINS", raising=False)
    return storage.Store(Clock())


@asynccontextmanager
async def server(db):
    app = create_app(db)
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        yield app, client


def auth(record):
    return {"authorization": f"Bearer {record['bearer']}"}


async def api(client, method, path, status=200, *, headers=None, code=None, **kwargs):
    response = await client.request(method, API + path, headers=headers, **kwargs)
    # Do not print credential-bearing response bodies on failure.
    assert response.status_code == status, f"{method} {path}"
    payload = response.json()
    if code:
        assert payload == {"code": code}
    return payload


async def token(client):
    return await api(client, "POST", "/admin/enrollment-tokens", 201, headers=ADMIN)


async def enroll(client, slug, *, credential=None, status=201, code=None):
    if credential is None:
        credential = await token(client)
    return await api(
        client,
        "POST",
        "/enroll",
        status,
        code=code,
        json={"slug": slug, "token": credential["token"]},
    )


async def join(
    client,
    machine,
    *,
    session=None,
    project="p_test",
    name="agent",
    status=201,
    code=None,
):
    return await api(
        client,
        "POST",
        "/join",
        status,
        headers=auth(machine),
        code=code,
        json={
            "project_id": project,
            "session_id": session or uuid4().hex,
            "name": name,
        },
    )


async def renew(client, joined, status=200):
    return await api(client, "POST", "/renew", status, headers=auth(joined))


async def send(
    client,
    sender,
    target,
    *,
    id=None,
    key=None,
    headers=None,
    status=201,
    code=None,
    **fields,
):
    req_headers = list(auth(sender).items()) if headers is None else list(headers)
    if key is not None:
        req_headers.append(("Idempotency-Key", key))
    return await api(
        client,
        "POST",
        "/send",
        status,
        headers=req_headers,
        code=code,
        json={
            "id": id or uuid4().hex,
            "to": target["address"],
            "kind": "info",
            "title": "test",
            "body": "hello",
            **fields,
        },
    )


async def ack(client, joined, cursor, *, status=200, code=None):
    return await api(
        client,
        "POST",
        "/ack",
        status,
        headers=auth(joined),
        code=code,
        json={"cursor": cursor},
    )


async def listing(client, path, **kwargs):
    return await api(client, "GET", f"/admin/{path}", headers=ADMIN, **kwargs)


@asynccontextmanager
async def sse(app, joined, *, after="", last=None):
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": b""})
    headers = [(k.encode(), v.encode()) for k, v in auth(joined).items()]
    if last is not None:
        headers.append((b"last-event-id", str(last).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": API + "/stream",
        "query_string": after.encode(),
        "headers": headers,
        "root_path": "",
    }
    task = asyncio.create_task(app(scope, incoming.get, outgoing.put))

    async def take():
        return await asyncio.wait_for(outgoing.get(), 3)

    async def frame():
        envelope = await take()
        assert envelope["type"] == "http.response.body"
        return envelope["body"].decode()

    try:
        start = await take()
        assert start["status"] == 200
        assert dict(start["headers"])[b"content-type"].startswith(b"text/event-stream")
        yield frame
    finally:
        incoming.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(task, 6)


async def past_heartbeats(frame):
    for _ in range(21):
        chunk = await frame()
        if chunk != ": heartbeat\n\n":
            return chunk
    pytest.fail("expected a non-heartbeat SSE frame, got more than 20 heartbeats")


async def message(frame):
    chunk = await past_heartbeats(frame)
    lines = chunk.splitlines()
    assert len(lines) == 4, "SSE data must survive HTTP client line splitting"
    cursor, event, data, blank = lines
    assert event == "event: message" and blank == ""
    assert cursor.startswith("id: ") and data.startswith("data: ")
    return int(cursor[4:]), json.loads(data[6:])


async def test_admin_identity_and_one_time_enrollment(db, monkeypatch):
    async with server(db) as (_, client):
        for headers in (
            {},
            {"tailscale-user-login": "Operator"},
            [*ADMIN.items(), *ADMIN.items()],
        ):
            await api(
                client, "GET", "/admin/machines", 403, headers=headers, code="forbidden"
            )
            await api(
                client,
                "POST",
                "/admin/enrollment-tokens",
                403,
                headers=headers,
                code="forbidden",
            )
        monkeypatch.delenv("NM_RELAY_ADMIN_LOGIN")
        await api(
            client, "GET", "/admin/machines", 403, headers=ADMIN, code="forbidden"
        )
        monkeypatch.setenv("NM_RELAY_ADMIN_LOGIN", "operator")
        fresh = await token(client)
        page = await listing(client, "enrollment-tokens")
        assert page["items"] == [{k: v for k, v in fresh.items() if k != "token"}]
        with closing(connect("relay")) as conn:
            assert conn.execute("SELECT secret FROM enrollment_tokens").fetchone()[
                0
            ] == storage.digest(fresh["token"])
        db.clock.now += 299
        machine = await enroll(client, "first", credential=fresh)
        await enroll(client, "other", credential=fresh, status=401, code="unauthorized")
        expired = await token(client)
        db.clock.now += 300
        assert (await listing(client, "enrollment-tokens"))["items"] == []
        await enroll(
            client, "other", credential=expired, status=401, code="unauthorized"
        )
        revoked = await token(client)
        assert await api(
            client, "DELETE", f"/admin/enrollment-tokens/{revoked['id']}", headers=ADMIN
        ) == {"ok": True}
        await enroll(
            client, "other", credential=revoked, status=401, code="unauthorized"
        )
        assert set((await listing(client, "machines"))["items"][0]) == {
            "id",
            "slug",
            "created_at",
            "revoked_at",
        }
        with closing(connect("relay")) as conn:
            assert conn.execute("SELECT secret FROM machines").fetchone()[
                0
            ] == storage.digest(machine["bearer"])
        await api(
            client,
            "POST",
            "/enroll",
            422,
            code="invalid_request",
            json={"slug": 12, "token": fresh["token"]},
        )


async def test_revoke_rebind_slug_invalidates_old_credentials_and_replay(db):
    async with server(db) as (app, client):
        old = await enroll(client, "first")
        fresh = await token(client)
        await enroll(
            client, "first", credential=fresh, status=409, code="machine_slug_in_use"
        )
        session = uuid4().hex
        joined = await join(client, old, session=session)
        sender = await join(client, await enroll(client, "second"))
        queued = await send(client, sender, joined)
        async with sse(app, joined) as frame:
            assert (await message(frame))[1]["id"] == queued["id"]
            await api(
                client, "DELETE", f"/admin/machines/{old['machine_id']}", headers=ADMIN
            )
            assert await frame() == ""
        await renew(client, joined, 401)
        await join(client, old, status=401, code="unauthorized")
        await send(client, sender, joined, status=409, code="recipient_not_joined")
        new = await enroll(client, "first", credential=fresh)
        assert new["machine_id"] != old["machine_id"]
        assert new["bearer"] != old["bearer"]
        await join(client, old, status=401, code="unauthorized")
        replacement = await join(client, new, session=session)
        assert replacement["address"] == joined["address"]
        live = await send(client, sender, replacement)
        async with sse(app, replacement) as frame:
            assert (await message(frame))[1]["id"] == live["id"]
        machines = (await listing(client, "machines"))["items"]
        by_id = {machine["id"]: machine for machine in machines}
        assert (
            by_id[old["machine_id"]]["revoked_at"]
            and by_id[new["machine_id"]]["revoked_at"] is None
        )


async def test_replace_same_session_closes_stream_and_retains_ack(db):
    async with server(db) as (app, client):
        machine = await enroll(client, "first")
        session = uuid4().hex
        target = await join(client, machine, session=session)
        sender = await join(client, machine, project="another")
        await join(client, machine, status=409, code="address_in_use")
        await send(client, sender, target)
        second = await send(client, sender, target)
        async with sse(app, target) as old_frame:
            cursor, _ = await message(old_frame)
            await ack(client, target, cursor)
            assert (await message(old_frame))[1]["id"] == second["id"]
            new = await join(client, machine, session=session)
            assert new["join_id"] != target["join_id"]
            await renew(client, target, 401)
            assert await old_frame() == ""
            async with sse(app, new) as new_frame:
                assert (await message(new_frame))[1]["id"] == second["id"]


@pytest.mark.parametrize("terminal", ["replace", "leave", "revoke", "expiry"])
async def test_terminal_join_discards_fetched_frame(db, monkeypatch, terminal):
    fetched, release = Event(), Event()
    async with server(db) as (app, client):
        machine = await enroll(client, "first")
        session = uuid4().hex
        target = await join(client, machine, session=session)
        queued = await send(client, target, target)
        next_event = db.next_event

        def hold_fetched_row(*args):
            event = next_event(*args)
            if event is not None and event[3]["id"] == queued["id"]:
                fetched.set()
                assert release.wait(5)
            return event

        monkeypatch.setattr(db, "next_event", hold_fetched_row)
        async with sse(app, target) as frame:
            try:
                assert await asyncio.wait_for(asyncio.to_thread(fetched.wait, 2), 3)
                async with asyncio.timeout(2):
                    if terminal == "replace":
                        await join(client, machine, session=session)
                    elif terminal == "leave":
                        await api(client, "POST", "/leave", headers=auth(target))
                    elif terminal == "revoke":
                        await api(
                            client,
                            "DELETE",
                            f"/admin/machines/{machine['machine_id']}",
                            headers=ADMIN,
                        )
                    else:
                        db.clock.now += storage.LEASE
            finally:
                release.set()
            chunk = await frame()
            assert chunk == "", (
                f"{terminal}: expected EOF, got {chunk.splitlines()[:2]!r}"
            )


async def test_address_presence_bearer_types_lease_and_join_limit(db):
    async with server(db) as (_, client):
        machine = await enroll(client, "first")
        sender = await join(client, machine)
        with closing(connect("relay")) as conn:
            secret = conn.execute(
                "SELECT secret FROM joins WHERE id = ?", (sender["join_id"],)
            ).fetchone()[0]
            matches_hash = secret == sha256(sender["bearer"].encode()).digest()
            assert matches_hash, "stored join secret must be SHA-256, not bearer text"
        await api(client, "POST", "/renew", 401, code="unauthorized")
        await api(
            client,
            "POST",
            "/renew",
            401,
            headers=[*auth(sender).items(), *auth(sender).items()],
            code="unauthorized",
        )
        await renew(client, machine, 401)
        await join(client, sender, status=401, code="unauthorized")
        for n in range(19):
            await join(client, machine, project=f"project-{n}")
        await join(client, machine, project="overflow", status=409, code="join_limit")
        page = await api(client, "GET", "/addresses?limit=1", headers=auth(sender))
        page2 = await api(
            client,
            "GET",
            "/addresses",
            headers=auth(sender),
            params={"cursor": page["next_cursor"]},
        )
        assert len(page["items"]) == 1 and len(page2["items"]) == 19
        assert page["items"][0]["address"] < page2["items"][0]["address"]
        db.clock.now += 89
        lease = await renew(client, sender)
        assert (
            datetime.fromisoformat(lease["lease_expires_at"]).timestamp()
            == db.clock() + 90
        )
        db.clock.now += 1
        assert (await api(client, "GET", "/addresses", headers=auth(sender)))[
            "items"
        ] == [{"address": sender["address"]}]
        states = [row["state"] for row in (await listing(client, "joins"))["items"]]
        assert states.count("stale") == 19 and states.count("active") == 1
        await api(client, "POST", "/leave", headers=auth(sender))
        await renew(client, sender, 401)


async def peers(client):
    machine = await enroll(client, "first")
    return (
        machine,
        await join(client, machine, project="sender"),
        await join(client, machine, project="recipient"),
    )


async def test_send_stamps_and_is_idempotent_with_validated_wire_limits(db):
    async with server(db) as (app, client):
        _, sender, target = await peers(client)
        session = next(
            row["session_id"]
            for row in (await listing(client, "joins"))["items"]
            if row["id"] == sender["join_id"]
        )
        await send(
            client,
            sender,
            {"address": "first/absent/agent"},
            status=409,
            code="recipient_not_joined",
        )
        text = "x\ndata: still text\r\n\u0085\u2028\u2029"
        sent = await send(
            client,
            sender,
            target,
            body=text,
            **{"from": "untrusted", "from_session_id": uuid4().hex},
        )
        assert (
            await send(client, sender, target, id=sent["id"], body=text, status=200)
            == sent
        )
        await send(
            client, sender, target, id=sent["id"], status=409, code="id_conflict"
        )
        await send(
            client,
            target,
            target,
            id=sent["id"],
            body=text,
            status=409,
            code="id_conflict",
        )
        full = await send(client, sender, target, title="🌵" * 200, body="é" * 32768)
        for fields in (
            {"kind": "assign"},
            {"title": ""},
            {"title": "🌵" * 201},
            {"body": "é" * 32769},
        ):
            await send(
                client, sender, target, status=422, code="invalid_request", **fields
            )
        await api(
            client,
            "POST",
            "/send",
            413,
            headers=auth(sender),
            code="request_too_large",
            content=b" " * (MAX_REQUEST + 1),
        )
        await api(
            client,
            "GET",
            "/stream?after=-1",
            422,
            headers=auth(target),
            code="invalid_request",
        )
        async with sse(app, target, after="after=999999", last="ignored") as frame:
            _, delivered = await message(frame)
            assert (
                delivered["id"],
                delivered["from"],
                delivered["from_session_id"],
                delivered["body"],
                delivered["expires_at"],
            ) == (sent["id"], sender["address"], session, text, sent["expires_at"])
            assert (await message(frame))[1]["id"] == full["id"]
        await api(client, "POST", "/leave", headers=auth(target))
        assert (
            await send(client, sender, target, id=sent["id"], body=text, status=200)
            == sent
        )
        page = await listing(client, "messages", params={"limit": 1})
        assert page["items"][0]["id"] == full["id"]
        assert (
            await listing(client, "messages", params={"cursor": page["next_cursor"]})
        )["items"][0]["id"] == sent["id"]
        await listing(
            client,
            "messages",
            status=422,
            code="invalid_request",
            params={"limit": 201},
        )


async def test_order_ack_and_replay_after_restart(db):
    async with server(db) as (app, client):
        _, sender, target = await peers(client)
        first = await send(client, sender, target)
        second = await send(client, sender, target)
        third = await send(client, sender, target)
        with closing(connect("relay")) as conn:
            replay = dict(conn.execute("SELECT message_id, cursor FROM replay"))
        await ack(client, target, 1, status=409, code="cursor_not_issued")
        async with sse(app, target) as frame:
            one, before = await message(frame)
            two, after = await message(frame)
            assert one < two and [before["id"], after["id"]] == [
                first["id"],
                second["id"],
            ]
            assert (one, two) == (replay[before["id"]], replay[after["id"]])
            assert await ack(client, target, two) == {"acked_cursor": two}
            assert await ack(client, target, one) == {"acked_cursor": two}
        by_id = {
            item["id"]: item for item in (await listing(client, "messages"))["items"]
        }
        assert (
            by_id[first["id"]]["delivery_state"]
            == by_id[second["id"]]["delivery_state"]
            == "acknowledged"
        )
        assert by_id[third["id"]]["delivery_state"] == "pending import"
    async with server(db) as (app, client), sse(app, target, last=2**63 - 1) as frame:
        cursor, delivered = await message(frame)
        assert cursor > two and delivered["id"] == third["id"]
        assert cursor == replay[delivered["id"]]
        await ack(client, target, cursor + 1, status=409, code="cursor_not_issued")


@pytest.mark.parametrize(
    "phase", ["before_query", "before_yield", "before_import", "before_ack"]
)
async def test_expiry_races_skip_dead_rows_and_ack_issued_cursors(
    db, monkeypatch, phase
):
    async with server(db) as (app, client):
        machine, sender, target = await peers(client)
        session = next(
            row["session_id"]
            for row in (await listing(client, "joins"))["items"]
            if row["id"] == target["join_id"]
        )
        dead = await send(client, sender, target)
        deadline = db.clock() + storage.TTL
        db.clock.now = deadline - 1
        sender = await join(client, machine, project="sender")
        target = await join(client, machine, project="recipient", session=session)
        live = await send(client, sender, target)
        if phase == "before_query":
            db.clock.now = deadline
            assert [
                item["id"] for item in (await listing(client, "messages"))["items"]
            ] == [live["id"]]
            with closing(connect("relay")) as conn:
                assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        if phase == "before_yield":
            query = db.next_event

            def expire_after_query(*args):
                event = query(*args)
                if event and event[3]["id"] == dead["id"]:
                    db.clock.now = deadline
                return event

            monkeypatch.setattr(db, "next_event", expire_after_query)
        imported = []
        async with sse(app, target) as frame:
            if phase in {"before_import", "before_ack"}:
                cursor, item = await message(frame)
                assert item["id"] == dead["id"]
                if phase == "before_ack":
                    imported.append(item["id"])
                    assert (
                        datetime.fromisoformat(item["expires_at"]).timestamp()
                        > db.clock()
                    )
                db.clock.now = deadline
                assert (
                    datetime.fromisoformat(item["expires_at"]).timestamp() <= db.clock()
                )
                await token(client)  # Prune after the item was issued, before ack.
                with closing(connect("relay")) as conn:
                    assert (
                        conn.execute(
                            "SELECT 1 FROM messages WHERE id = ?", (dead["id"],)
                        ).fetchone()
                        is None
                    )
                assert await ack(client, target, cursor) == {"acked_cursor": cursor}
            cursor, item = await message(frame)
            assert item["id"] == live["id"]
            imported.append(item["id"])
            assert imported == (
                [dead["id"], live["id"]] if phase == "before_ack" else [live["id"]]
            )
            assert await ack(client, target, cursor) == {"acked_cursor": cursor}


async def test_cap_and_pair_prune_preserve_live_rows_and_replace_expired_id_outside_batch(
    db, monkeypatch
):
    async with server(db) as (_, client):
        machine, sender, target = await peers(client)
        monkeypatch.setattr(storage, "CAP", 2)
        original = await send(client, sender, target)
        assert (
            await send(client, sender, target, id=original["id"], status=200)
            == original
        )
        await send(client, sender, target, status=503, code="capacity")
        with closing(connect("relay")) as conn, conn:
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                conn.execute("DELETE FROM messages WHERE id = ?", (original["id"],))
            ids = [f"{n:032x}" for n in range(1_001)]
            conn.executemany(
                'INSERT INTO messages SELECT ?, sender, "from", from_session_id, "to", to_session_id, kind, title, body, '
                "in_reply_to, created_at - 1, expires_at - 1, NULL FROM messages WHERE id = ?",
                [(id, original["id"]) for id in ids],
            )
            conn.executemany(
                "INSERT INTO replay (recipient, message_id, created_at, expires_at) SELECT recipient, ?, created_at - 1, "
                "expires_at - 1 FROM replay WHERE message_id = ?",
                [(id, original["id"]) for id in ids],
            )
        db.clock.now += storage.TTL - 2
        sender = await join(client, machine, project="sender")
        target = await join(client, machine, project="recipient")
        db.clock.now += 2
        assert (await listing(client, "messages"))["items"] == []
        monkeypatch.setattr(storage, "CAP", 4)
        replacement = await send(
            client, sender, target, id=original["id"], body="replacement"
        )
        assert replacement["expires_at"] != original["expires_at"]
        with closing(connect("relay")) as conn:
            assert set(map(tuple, conn.execute("SELECT id FROM messages"))) == {
                (ids[-1],),
                (original["id"],),
            }
            assert set(map(tuple, conn.execute("SELECT message_id FROM replay"))) == {
                (ids[-1],),
                (original["id"],),
            }
            assert list(conn.execute("PRAGMA foreign_key_check")) == []
    async with server(db) as (_, client):
        assert [
            item["id"] for item in (await listing(client, "messages"))["items"]
        ] == [original["id"]]
        with closing(connect("relay")) as conn:
            assert conn.execute("SELECT count(*) FROM replay").fetchone()[0] == 1


async def test_idle_heartbeat_notify_after_commit_and_replacement(db, monkeypatch):
    monkeypatch.setattr(transport, "HEARTBEAT", 0.1)
    async with server(db) as (app, client):
        _, sender, target = await peers(client)
        async with sse(app, target) as old_frame:
            assert await old_frame() == ": heartbeat\n\n"
            async with sse(app, target) as frame:
                # The old stream can still beat while the replacement is being set up.
                assert await past_heartbeats(old_frame) == ""
                notifier = app.state.notifier
                real_notify = notifier.notify
                committed = Event()

                def check_commit(recipient):
                    with closing(connect("relay")) as conn:
                        if (
                            conn.execute(
                                "SELECT count(*) FROM replay WHERE recipient = ?",
                                (recipient,),
                            ).fetchone()[0]
                            == 1
                        ):
                            committed.set()
                    real_notify(recipient)

                monkeypatch.setattr(notifier, "notify", check_commit)
                sent = await send(client, sender, target)
                assert committed.is_set()
                assert (await message(frame))[1]["id"] == sent["id"]
                notifier.close()
                assert await frame() == ""
        assert not app.state.notifier.waiters


async def test_busy_database_is_a_retryable_503(db, monkeypatch):
    monkeypatch.setattr(nm_core.db, "BUSY_TIMEOUT", 0.001)
    async with server(db) as (_, client):
        with closing(connect("relay")) as lock:
            lock.execute("BEGIN IMMEDIATE")
            try:
                response = await client.post(
                    API + "/admin/enrollment-tokens", headers=ADMIN
                )
            finally:
                lock.rollback()
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json() == {"code": "busy"}


async def test_locked_replay_allows_heartbeats_and_other_recipient_then_resumes(
    db, monkeypatch
):
    monkeypatch.setattr(transport, "HEARTBEAT", 0.03)
    async with server(db) as (app, client):
        _, other, target = await peers(client)
        sent = await send(client, other, target)
        with closing(connect("relay")) as lock:
            lock.execute("BEGIN IMMEDIATE")
            try:
                async with sse(app, target) as first, sse(app, other) as second:
                    assert await first() == ": heartbeat\n\n"
                    assert await second() == ": heartbeat\n\n"
                    assert (await client.get("/relay/healthz")).json() == {
                        "status": "ok"
                    }
                    lock.rollback()
                    while (chunk := await first()) == ": heartbeat\n\n":
                        pass
                    assert json.loads(chunk.split("\n")[2][6:])["id"] == sent["id"]
            finally:
                lock.rollback()


async def test_cancel_drains_query_and_does_not_requery(db, monkeypatch):
    started, release, drained = Event(), Event(), Event()
    queries = []
    async with server(db) as (app, client):
        _, _, target = await peers(client)
        original = db.next_event

        def pause(*args):
            queries.append(1)
            started.set()
            try:
                assert release.wait(4)
                return original(*args)
            finally:
                drained.set()

        monkeypatch.setattr(db, "next_event", pause)

        async def disconnect():
            async with sse(app, target):
                assert await asyncio.to_thread(started.wait, 2)

        task = asyncio.create_task(disconnect())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            async with asyncio.timeout(2):
                while app.state.notifier.waiters:
                    await asyncio.sleep(0)
            assert not task.done() and not drained.is_set()
        finally:
            release.set()
            await asyncio.wait_for(task, 5)
        assert drained.is_set() and queries == [1]


async def test_send_idempotency_key_replay_after_restart_and_conflict(db, monkeypatch):
    key = uuid4().hex
    reply_id = uuid4().hex
    notified = []

    def track_notify(app):
        real_notify = app.state.notifier.notify

        def record_notify(recipient):
            notified.append(recipient)
            real_notify(recipient)

        monkeypatch.setattr(app.state.notifier, "notify", record_notify)

    async with server(db) as (app, client):
        track_notify(app)
        machine, sender, target = await peers(client)
        other_target = await join(client, machine, project="other-target")
        sent = await send(client, sender, target, key=key, in_reply_to=reply_id)
        assert len(notified) == 1
        assert _counts() == (1, 1, 1)

        replayed = await send(
            client,
            sender,
            target,
            id=sent["id"],
            key=key,
            in_reply_to=reply_id,
            status=201,
        )
        assert replayed == sent
        assert len(notified) == 1
        assert _counts() == (1, 1, 1)

        sentinel = await send(client, sender, target, body="after-replay")
        assert len(notified) == 2
        async with sse(app, target) as frame:
            assert (await message(frame))[1]["id"] == sent["id"]
            assert (await message(frame))[1]["id"] == sentinel["id"]

    reopened = storage.Store(db.clock)
    async with server(reopened) as (app, client):
        track_notify(app)
        replayed = await send(
            client,
            sender,
            target,
            id=sent["id"],
            key=key,
            in_reply_to=reply_id,
            status=201,
        )
        assert replayed == sent
        assert len(notified) == 2
        assert _counts() == (2, 2, 1)

        for changed in (
            {"id": uuid4().hex},
            {"to": other_target["address"]},
            {"kind": "question"},
            {"title": "changed"},
            {"body": "changed"},
            {"in_reply_to": None},
            {"in_reply_to": uuid4().hex},
        ):
            await send(
                client,
                sender,
                target,
                key=key,
                status=409,
                code="idempotency_conflict",
                **{"id": sent["id"], "in_reply_to": reply_id, **changed},
            )
        assert len(notified) == 2
        assert _counts() == (2, 2, 1)

        await api(client, "POST", "/leave", headers=auth(target))
        assert (
            await send(
                client,
                sender,
                target,
                id=sent["id"],
                key=key,
                in_reply_to=reply_id,
                status=201,
            )
            == sent
        )
        await send(
            client,
            sender,
            target,
            id=uuid4().hex,
            key=key,
            in_reply_to=reply_id,
            status=409,
            code="idempotency_conflict",
        )

        # Failed sends do not persist receipts; key can succeed once recipient rejoins.
        retry_key = uuid4().hex
        await send(
            client,
            sender,
            target,
            key=retry_key,
            status=409,
            code="recipient_not_joined",
        )
        assert _counts() == (2, 2, 1)
        rejoined = await join(client, machine, project="recipient")
        delivered = await send(client, sender, rejoined, key=retry_key, status=201)
        assert delivered["id"]
        assert _counts() == (3, 3, 2)


def _counts():
    with closing(connect("relay")) as conn:
        return tuple(
            conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("messages", "replay", "send_receipts")
        )


async def _raw_post_send(app, headers, payload):
    body = json.dumps(payload).encode()
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": body, "more_body": False})
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": API + "/send",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            *headers,
        ],
        "root_path": "",
    }
    await app(scope, incoming.get, outgoing.put)
    start = await outgoing.get()
    response_body = b""
    while not outgoing.empty():
        event = await outgoing.get()
        if event["type"] == "http.response.body":
            response_body += event.get("body", b"")
    return start["status"], json.loads(response_body)


async def test_send_idempotency_key_header_validation_does_zero_writes(db, monkeypatch):
    valid = uuid4().hex
    other = uuid4().hex
    notified = []
    async with server(db) as (app, client):
        monkeypatch.setattr(app.state.notifier, "notify", notified.append)
        _, sender, target = await peers(client)
        base_headers = list(auth(sender).items())
        for bad_headers in (
            [*base_headers, ("Idempotency-Key", "")],
            [*base_headers, ("Idempotency-Key", valid.upper())],
            [*base_headers, ("Idempotency-Key", "A" + "0" * 31)],
            [*base_headers, ("Idempotency-Key", "a" * 31)],
            [*base_headers, ("Idempotency-Key", "a" * 33)],
            [*base_headers, ("Idempotency-Key", "g" * 32)],
            [*base_headers, ("Idempotency-Key", str(uuid4()))],
            [*base_headers, ("Idempotency-Key", f"{valid},{valid}")],
            [
                *base_headers,
                ("Idempotency-Key", valid),
                ("idempotency-key", valid),
            ],
            [
                *base_headers,
                ("Idempotency-Key", valid),
                ("Idempotency-Key", other),
            ],
        ):
            await send(
                client,
                sender,
                target,
                headers=bad_headers,
                status=422,
                code="invalid_request",
            )
        # Verify raw leading/trailing whitespace is not normalized.
        payload = {
            "id": uuid4().hex,
            "to": target["address"],
            "kind": "info",
            "title": "test",
            "body": "hello",
        }
        raw_auth = (b"authorization", f"Bearer {sender['bearer']}".encode())
        for padded in (f" {valid}", f"{valid} ", f"\t{valid}"):
            status, body = await _raw_post_send(
                app, [raw_auth, (b"idempotency-key", padded.encode())], payload
            )
            assert status == 422
            assert body == {"code": "invalid_request"}
        assert _counts() == (0, 0, 0)
        assert notified == []


async def test_send_idempotency_key_sender_scope_and_legacy_behavior(db, monkeypatch):
    shared_key = uuid4().hex
    notified = []
    async with server(db) as (app, client):
        real_notify = app.state.notifier.notify

        def track(recipient):
            notified.append(recipient)
            real_notify(recipient)

        monkeypatch.setattr(app.state.notifier, "notify", track)
        machine1 = await enroll(client, "first")
        machine2 = await enroll(client, "second")
        s1_session = uuid4().hex
        sender1 = await join(client, machine1, project="sender1", session=s1_session)
        sender2 = await join(client, machine1, project="sender2")
        sender3 = await join(client, machine2, project="sender3")
        target = await join(client, machine1, project="recipient")

        sent1 = await send(client, sender1, target, key=shared_key, body="from-1")
        assert len(notified) == 1

        # Re-joining with the same durable sender identity preserves key scope.
        sender1_rejoined = await join(
            client, machine1, project="sender1", session=s1_session
        )
        assert sender1_rejoined["join_id"] != sender1["join_id"]
        assert (
            await send(
                client,
                sender1_rejoined,
                target,
                id=sent1["id"],
                key=shared_key,
                body="from-1",
                status=201,
            )
            == sent1
        )
        assert len(notified) == 1
        await send(
            client,
            sender1_rejoined,
            target,
            id=uuid4().hex,
            key=shared_key,
            body="from-1",
            status=409,
            code="idempotency_conflict",
        )

        # Another sender colliding on live body id gets legacy id_conflict and writes no receipt.
        await send(
            client,
            sender2,
            target,
            id=sent1["id"],
            key=shared_key,
            body="from-1",
            status=409,
            code="id_conflict",
        )
        assert _counts() == (1, 1, 1)

        # Different senders may reuse the same key independently.
        sent2 = await send(client, sender2, target, key=shared_key, body="from-2")
        sent3 = await send(client, sender3, target, key=shared_key, body="from-3")
        assert len({sent1["id"], sent2["id"], sent3["id"]}) == 3
        assert (
            await send(
                client,
                sender2,
                target,
                id=sent2["id"],
                key=shared_key,
                body="from-2",
                status=201,
            )
            == sent2
        )
        assert (
            await send(
                client,
                sender3,
                target,
                id=sent3["id"],
                key=shared_key,
                body="from-3",
                status=201,
            )
            == sent3
        )
        assert len(notified) == 3

        # Legacy unkeyed callers preserve 200 dedupe and 409 id_conflict.
        assert (
            await send(
                client,
                sender1_rejoined,
                target,
                id=sent1["id"],
                body="from-1",
                status=200,
            )
            == sent1
        )
        await send(
            client,
            sender1_rejoined,
            target,
            id=sent1["id"],
            body="mutated",
            status=409,
            code="id_conflict",
        )

        # Keyed send matching an existing unkeyed message stores and replays status 200.
        unkeyed = await send(client, sender1_rejoined, target, body="legacy-first")
        assert len(notified) == 4
        late_key = uuid4().hex
        assert (
            await send(
                client,
                sender1_rejoined,
                target,
                id=unkeyed["id"],
                key=late_key,
                body="legacy-first",
                status=200,
            )
            == unkeyed
        )
        assert len(notified) == 4
        assert (
            await send(
                client,
                sender1_rejoined,
                target,
                id=unkeyed["id"],
                key=late_key,
                body="legacy-first",
                status=200,
            )
            == unkeyed
        )
        assert len(notified) == 4
        await send(
            client,
            sender1_rejoined,
            target,
            id=unkeyed["id"],
            key=late_key,
            body="different",
            status=409,
            code="idempotency_conflict",
        )

        # New key with existing live body id and mismatched content preserves id_conflict.
        conflict_key = uuid4().hex
        before_counts = _counts()
        await send(
            client,
            sender1_rejoined,
            target,
            id=unkeyed["id"],
            key=conflict_key,
            body="different",
            status=409,
            code="id_conflict",
        )
        assert _counts() == before_counts


async def test_send_idempotency_key_atomic_rollback(db, monkeypatch):
    key = uuid4().hex
    msg_id = uuid4().hex
    notified = []
    async with server(db) as (app, client):
        real_notify = app.state.notifier.notify

        def track(recipient):
            notified.append(recipient)
            real_notify(recipient)

        monkeypatch.setattr(app.state.notifier, "notify", track)
        _, sender, target = await peers(client)
        with closing(connect("relay")) as conn, conn:
            conn.execute(
                "CREATE TRIGGER fail_receipt BEFORE INSERT ON send_receipts "
                "BEGIN SELECT RAISE(ABORT, 'simulated receipt failure'); END;"
            )
        with pytest.raises(sqlite3.IntegrityError, match="simulated receipt failure"):
            await send(client, sender, target, id=msg_id, key=key)
        assert _counts() == (0, 0, 0)
        assert notified == []

        with closing(connect("relay")) as conn, conn:
            conn.execute("DROP TRIGGER fail_receipt")
        sent = await send(client, sender, target, id=msg_id, key=key, status=201)
        assert sent["id"] == msg_id
        assert _counts() == (1, 1, 1)
        assert len(notified) == 1


async def test_send_idempotency_key_retention_cascade_and_reuse(db):
    key = uuid4().hex
    sender_session = uuid4().hex
    async with server(db) as (_, client):
        machine = await enroll(client, "first")
        sender = await join(client, machine, project="sender", session=sender_session)
        target = await join(client, machine, project="recipient")
        first = await send(client, sender, target, key=key, body="first")
        assert _counts() == (1, 1, 1)

        db.clock.now += storage.TTL - 1
        sender = await join(client, machine, project="sender", session=sender_session)
        target = await join(client, machine, project="recipient")
        assert (
            await send(
                client,
                sender,
                target,
                id=first["id"],
                key=key,
                body="first",
                status=201,
            )
            == first
        )
        await send(
            client,
            sender,
            target,
            key=key,
            body="second",
            status=409,
            code="idempotency_conflict",
        )

        # Expiry + prune cascades send_receipts and allows key reuse.
        db.clock.now += 1
        await token(client)
        assert _counts() == (0, 0, 0)
        with closing(connect("relay")) as conn:
            assert list(conn.execute("PRAGMA foreign_key_check")) == []

        second = await send(client, sender, target, key=key, body="second")
        assert second["id"] != first["id"]
        assert second["expires_at"] != first["expires_at"]
        assert _counts() == (1, 1, 1)

        # Outside PRUNE_BATCH (>1000 earlier expired rows), expired receipt still permits reuse.
        with closing(connect("relay")) as conn, conn:
            ids = [f"{n:032x}" for n in range(1_001)]
            conn.executemany(
                'INSERT INTO messages SELECT ?, sender, "from", from_session_id, "to", to_session_id, kind, title, body, '
                "in_reply_to, created_at - 1, expires_at - 1, NULL FROM messages WHERE id = ?",
                [(mid, second["id"]) for mid in ids],
            )
            conn.executemany(
                "INSERT INTO replay (recipient, message_id, created_at, expires_at) SELECT recipient, ?, created_at - 1, "
                "expires_at - 1 FROM replay WHERE message_id = ?",
                [(mid, second["id"]) for mid in ids],
            )
        db.clock.now += storage.TTL - 2
        sender = await join(client, machine, project="sender", session=sender_session)
        target = await join(client, machine, project="recipient")
        db.clock.now += 2
        third = await send(client, sender, target, key=key, body="third")
        assert third["id"] != second["id"]
        assert third["expires_at"] != second["expires_at"]
        with closing(connect("relay")) as conn:
            assert [
                row["message_id"]
                for row in conn.execute(
                    "SELECT message_id FROM send_receipts WHERE key = ?", (key,)
                )
            ] == [third["id"]]
            assert list(conn.execute("PRAGMA foreign_key_check")) == []


async def test_send_idempotency_key_capacity_accounting(db, monkeypatch):
    key1 = uuid4().hex
    key2 = uuid4().hex
    async with server(db) as (_, client):
        _, sender, target = await peers(client)
        monkeypatch.setattr(storage, "CAP", 2)
        await send(client, sender, target, key=key1, status=503, code="capacity")
        assert _counts() == (0, 0, 0)

        unkeyed = await send(client, sender, target, status=201)
        assert _counts() == (1, 1, 0)
        await send(
            client,
            sender,
            target,
            id=unkeyed["id"],
            key=key1,
            status=503,
            code="capacity",
        )
        assert _counts() == (1, 1, 0)
        assert (
            await send(client, sender, target, id=unkeyed["id"], status=200) == unkeyed
        )

        # CAP=5 fits existing unkeyed (2 rows) + new keyed (3 rows); replay stays allowed at cap.
        monkeypatch.setattr(storage, "CAP", 5)
        keyed = await send(client, sender, target, key=key1, status=201)
        assert _counts() == (2, 2, 1)
        assert (
            await send(client, sender, target, id=keyed["id"], key=key1, status=201)
            == keyed
        )
        await send(client, sender, target, status=503, code="capacity")
        await send(client, sender, target, key=key2, status=503, code="capacity")
        assert _counts() == (2, 2, 1)
