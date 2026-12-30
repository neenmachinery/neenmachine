import io
import json

import pytest
from fastapi.testclient import TestClient
from nm_svc_accounts import app as accounts_app
from nm_svc_accounts import linear, linear_hooks, store

KEY_CANARY = "lin_api_" + "Canary9" * 6
ORIGIN = "https://host.example.ts.net:10000"
URL = "https://host.example.ts.net:8443/webhooks/linear"
TYPES = ["Comment", "Issue"]


class StandInLinear:
    """Linear's GraphQL API for the reconcile: teams, webhooks, and their mutations."""

    def __init__(self, admin=True):
        self.admin = admin
        self.teams = [
            {"id": "t-eng", "key": "ENG", "visibility": "public"},
            {"id": "t-ops", "key": "OPS", "visibility": "private"},
            {"id": "t-sec", "key": "SEC", "visibility": "restricted"},
        ]
        mine = {"url": URL, "resourceTypes": TYPES, "enabled": True}
        self.hooks = {
            # Someone else's hook: never changed or deleted.
            "h-foreign": {
                "url": "https://ci.example.com/linear",
                "enabled": True,
                "allPublicTeams": True,
                "resourceTypes": ["Issue"],
                "team": None,
            },
            # Ours, disabled by Linear after failures: re-enabled.
            "h-ops": mine
            | {"enabled": False, "allPublicTeams": False}
            | {"team": {"id": "t-ops"}},
            # Ours on a team that no longer exists: deleted.
            "h-gone": mine | {"allPublicTeams": False, "team": {"id": "t-gone"}},
        }
        self.writes = []
        self.next_id = 0

    def answer(self, request, key):
        assert key == KEY_CANARY
        query, variables = request["query"], request.get("variables") or {}
        operation = query.split()[1].split("(")[0]
        page = {"hasNextPage": False, "endCursor": None}
        if operation == "AccountsHooksViewer":
            return {"viewer": {"admin": self.admin}}
        assert self.admin, "a non-admin key never reads or makes hooks"
        if operation == "AccountsHooksTeams":
            return {"teams": {"nodes": self.teams, "pageInfo": page}}
        if operation == "AccountsHooks":
            nodes = [{"id": hook_id} | hook for hook_id, hook in self.hooks.items()]
            return {"webhooks": {"nodes": nodes, "pageInfo": page}}
        self.writes.append((operation, variables))
        if operation == "AccountsHookCreate":
            self.next_id += 1
            hook_id = f"h-new-{self.next_id}"
            data = variables["input"]
            team = {"id": data["teamId"]} if "teamId" in data else None
            self.hooks[hook_id] = {
                "url": data["url"],
                "enabled": data["enabled"],
                "allPublicTeams": data.get("allPublicTeams", False),
                "resourceTypes": data["resourceTypes"],
                "team": team,
            }
            return {"webhookCreate": {"success": True, "webhook": {"id": hook_id}}}
        if operation == "AccountsHookUpdate":
            update = dict(variables["input"])
            update.pop("secret")
            self.hooks[variables["id"]] |= update
            return {"webhookUpdate": {"success": True}}
        if operation == "AccountsHookDelete":
            del self.hooks[variables["id"]]
            return {"webhookDelete": {"success": True}}
        raise AssertionError(f"unexpected {operation}")

    def connection(self, host, timeout):
        api = self

        class Connection:
            def request(self, method, path, body, headers):
                assert (host, method, path) == ("api.linear.app", "POST", "/graphql")
                self.payload = api.answer(json.loads(body), headers["Authorization"])

            def getresponse(self):
                response = io.BytesIO(json.dumps({"data": self.payload}).encode())
                response.status = 200
                return response

            def close(self):
                pass

        return Connection()


@pytest.fixture
def linear_api(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", ORIGIN)
    store.initialize()
    key = bytes(range(32))
    saved = store.save_connection(
        key,
        provider="linear",
        account="example",
        account_id="org-example",
        identity={"user": "Sam", "user_id": "u1", "admin": True, "workspace": "Ex"},
        scopes=[],
        secrets_by_kind={linear.KIND: KEY_CANARY},
    )

    def start(admin=True):
        stand_in = StandInLinear(admin)
        monkeypatch.setattr(linear, "HTTPSConnection", stand_in.connection)
        return stand_in

    return start, key, store.get_connection(saved["id"])


def test_reconcile_makes_public_and_private_team_hooks_and_leaves_foreign_ones(
    linear_api, monkeypatch, caplog
):
    start, key, connection = linear_api
    stand_in = start()
    summary = linear_hooks.reconcile(key, connection)
    secret = store.webhook_secret(key, connection)
    wanted = {"enabled": True, "resourceTypes": TYPES, "secret": secret}
    made = {"url": URL, "label": linear_hooks.LABEL} | wanted
    assert stand_in.writes == [
        ("AccountsHookDelete", {"id": "h-gone"}),
        ("AccountsHookCreate", {"input": {"allPublicTeams": True} | made}),
        ("AccountsHookUpdate", {"id": "h-ops", "input": {"url": URL} | wanted}),
        ("AccountsHookCreate", {"input": {"teamId": "t-sec"} | made}),
    ]
    assert stand_in.hooks["h-foreign"]["url"] != URL
    assert summary | {"reconciled_at": None} == {
        "reconciled_at": None,
        "state": "ok",
        "public": True,
        "teams": ["OPS", "SEC"],
        "errors": 0,
    }
    # The broker answers activity this secret for Linear's signature check.
    assert store.webhook_secrets(key, "linear") == [
        {"connection": connection.id, "current": secret}
    ]

    stand_in.writes.clear()
    linear_hooks.reconcile(key, connection)
    assert stand_in.writes == [], "a reconcile with nothing to fix writes nothing"

    # A new public origin: our hooks are found by their stored ids and moved, never
    # made a second time.
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://moved.example.ts.net:10000")
    moved = "https://moved.example.ts.net:8443/webhooks/linear"
    linear_hooks.reconcile(key, connection)
    assert [op for op, _ in stand_in.writes] == ["AccountsHookUpdate"] * 3
    assert sorted(h["url"] for h in stand_in.hooks.values()) == [
        "https://ci.example.com/linear",
        moved,
        moved,
        moved,
    ]

    listed = json.dumps(store.list_connections())
    assert secret not in listed and KEY_CANARY not in listed
    assert secret not in caplog.text and KEY_CANARY not in caplog.text

    # Disconnect deletes ours (by stored id) and nothing else.
    monkeypatch.setattr(accounts_app.vault, "key", key)
    gone = TestClient(accounts_app.app).delete(
        f"/accounts/api/connections/{connection.id}"
    )
    assert (gone.status_code, gone.json()) == (200, {"notice": None})
    assert list(stand_in.hooks) == ["h-foreign"]
    assert store.connections_of("linear") == []


def test_a_non_admin_key_keeps_polling_and_shows_needs_admin(linear_api):
    start, key, connection = linear_api
    stand_in = start(admin=False)
    assert linear_hooks.reconcile(key, connection)["state"] == "needs_admin"
    assert stand_in.writes == []
    (listed,) = store.list_connections()
    assert listed["status"] == "connected", "the poll still gets the key"
    assert listed["webhooks"]["state"] == "needs_admin"
