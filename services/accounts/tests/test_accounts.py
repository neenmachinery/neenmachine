import hashlib
import io
import json
import logging
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient
from nm_core import accounts
from nm_core.keychain import KeyLoadResult
from nm_platform import accounts_cli, cli
from nm_svc_accounts import app as accounts_app
from nm_svc_accounts import broker, github, linear

# Shaped like a Linear key; planted to prove it never leaves the broker or the vault.
CANARY = "lin_api_" + "Canary7" * 6
OTHER = "lin_api_" + "Second8" * 6
WORKSPACES = {
    CANARY: ("alpha", "org-alpha"),
    OTHER: ("beta", "org-beta"),
}


class FakeKeychain:
    def __init__(self, status="key_missing"):
        self.status = status
        self.key = None

    def load_master_key(self):
        if self.key is not None:
            return KeyLoadResult("ok", self.key)
        return KeyLoadResult(self.status)

    def check_presence(self):
        return "present" if self.key is not None else "key_missing"

    def store_master_key(self, master_key):
        if self.status != "key_missing":
            return self.status
        self.key = master_key
        return "ok"


@pytest.fixture
def service(monkeypatch, caplog):
    """The accounts app with its broker on a short private socket and a fake Keychain."""
    caplog.set_level(logging.DEBUG)
    root = Path(tempfile.mkdtemp(prefix="nm-acct-"))
    monkeypatch.setenv("NM_DATA_DIR", str(root))
    identified = []

    def identify(value):
        identified.append(value)
        account, account_id = WORKSPACES[value]
        return {
            "account": account,
            "account_id": account_id,
            "identity": {
                "user": "Sam Example",
                "user_id": "u1",
                "admin": True,
                "workspace": account,
            },
            "scopes": [],
        }

    monkeypatch.setattr(linear, "identify", identify)
    keychain = FakeKeychain()

    def start(status="key_missing"):
        keychain.status = status
        monkeypatch.setattr(accounts_app, "vault", broker.Vault(keychain))
        return TestClient(accounts_app.app)

    accounts._cache.clear()
    yield start, root, identified
    accounts._cache.clear()
    shutil.rmtree(root, ignore_errors=True)


def _import(value, kind="linear"):
    out, err = io.StringIO(), io.StringIO()
    code = accounts_cli.run_import(kind, read=lambda _: value, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _grants(root):
    with closing(sqlite3.connect(root / "accounts" / "accounts.db")) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("SELECT * FROM grants ORDER BY id")]


def test_import_seals_and_the_token_never_leaves_the_broker(service, caplog):
    start, root, identified = service
    with start() as client:
        code, out, err = _import(CANARY)
        assert (code, err) == (0, "")
        assert out == "accounts: linear connected as alpha (status connected)\n"
        assert identified == [CANARY]

        # The broker opens what it sealed, for a client the policy allows.
        grant = accounts.token("activity", "linear", "read")
        assert (grant.access_token, grant.expires_at, grant.account) == (
            CANARY,
            None,
            "alpha",
        )
        assert CANARY not in repr(grant)

        listed = client.get("/accounts/api/connections")
        assert listed.status_code == 200
        assert CANARY not in listed.text
        [connection] = listed.json()["connections"]
        assert connection["account"] == "alpha"
        assert connection["clients"][0]["client"] == "activity"
        assert accounts.connections("activity")["key"] == "ok"
        assert CANARY not in str(accounts.connections("activity"))

        rows = _grants(root)
        assert [row["outcome"] for row in rows] == ["imported", "granted"]
        assert rows[1]["fingerprint"] == hashlib.sha256(CANARY.encode()).hexdigest()[:8]
        assert rows[1]["peer_pid"] is not None

        gone = client.delete(f"/accounts/api/connections/{connection['id']}")
        assert (gone.status_code, gone.json()) == (200, {"notice": None})
        accounts._cache.clear()
        with pytest.raises(accounts.NotConnected):
            accounts.token("activity", "linear", "read")

    for path in (root / "accounts").iterdir():
        if path.is_file():
            assert CANARY.encode() not in path.read_bytes(), path.name
    assert CANARY not in caplog.text


def test_import_refuses_argv_and_wrong_shapes_without_echo(service, capsys, caplog):
    start, _, identified = service
    for argv in (
        ["accounts-import", "linear", CANARY],
        ["accounts-import", CANARY],
        ["accounts-import"],
    ):
        with pytest.raises(SystemExit) as exit_:
            cli.parser().parse_args(argv)
        assert exit_.value.code == 2
    captured = capsys.readouterr()
    assert CANARY not in captured.out + captured.err
    assert "never pass secrets on the command line" in captured.err

    wrong = "lin_api_short" + "Canary7"
    with start():
        for value in (wrong, CANARY + "\x00", "ghp_" + "Canary7" * 6):
            code, out, err = _import(value)
            assert code == 1 and out == ""
            assert "wrong shape" in err and "Canary7" not in err
        assert identified == []
    assert "Canary7" not in caplog.text


def test_policy_refusals_are_audited(service):
    start, root, _ = service
    with start():
        assert _import(CANARY)[0] == 0
        for client, purpose in (
            ("agent", "read"),
            ("intruder", "read"),
            ("activity", "write"),
        ):
            with pytest.raises(accounts.Refused) as refused:
                accounts.token(client, "linear", purpose)
            assert refused.value.code == "forbidden"
        with pytest.raises(accounts.Refused):
            accounts.request(
                "POST",
                "/v1/import",
                "activity",
                {"provider": "linear", "kind": "api_key", "value": OTHER},
            )
    rows = _grants(root)
    assert [(row["client"], row["purpose"], row["outcome"]) for row in rows[1:]] == [
        ("agent", "read", "forbidden"),
        ("intruder", "read", "forbidden"),
        ("activity", "write", "forbidden"),
        ("activity", "import", "forbidden"),
    ]
    assert all(row["fingerprint"] is None for row in rows[1:])


def test_account_selection_and_ambiguous_account(service):
    start, root, _ = service
    with start():
        assert _import(CANARY)[0] == 0
        assert _import(OTHER)[0] == 0
        with pytest.raises(accounts.Ambiguous) as ambiguous:
            accounts.token("activity", "linear")
        assert ambiguous.value.code == "ambiguous_account"
        assert (
            accounts.token("activity", "linear", account="beta").access_token == OTHER
        )
        assert (
            accounts.token(
                "mcp-gateway", "linear", "write", account="alpha"
            ).access_token
            == CANARY
        )
        with pytest.raises(accounts.NotConnected):
            accounts.token("activity", "linear", account="gamma")
    outcomes = [(row["account"], row["outcome"]) for row in _grants(root)[2:]]
    assert outcomes == [
        (None, "ambiguous_account"),
        ("beta", "granted"),
        ("alpha", "granted"),
        ("gamma", "not_connected"),
    ]


def test_locked_keychain_fails_closed(service):
    start, root, _ = service
    with start(status="keychain_locked") as client:
        assert client.get("/accounts/healthz").json()["key"] == "key_unavailable"
        code, _, err = _import(CANARY)
        assert code == 1 and "Keychain locked" in err
        with pytest.raises(accounts.Unavailable):
            accounts.token("activity", "linear")
        assert accounts.connections("activity")["key"] == "key_unavailable"
    assert [row["outcome"] for row in _grants(root)] == ["unavailable", "unavailable"]


GITHUB_CANARY = "ghp_" + "Canary5" * 6
FULL_SCOPES = "admin:org_hook, admin:repo_hook, repo, workflow, gist"


class _GitHubUser:
    """api.github.com GET /user: records the request, answers like GitHub."""

    requests: ClassVar[list] = []
    scopes: str | None = FULL_SCOPES
    status = 200

    def __init__(self, host, timeout):
        self.host = host

    def request(self, method, path, headers):
        type(self).requests.append((self.host, method, path, headers))

    def getresponse(self):
        cls = type(self)

        class Response(io.BytesIO):
            status = cls.status

            def getheader(self, name):
                return cls.scopes if name == "X-OAuth-Scopes" else None

        return Response(json.dumps({"login": "octo-user", "id": 42}).encode())

    def close(self):
        pass


@pytest.fixture
def github_api(monkeypatch):
    _GitHubUser.requests, _GitHubUser.scopes, _GitHubUser.status = [], FULL_SCOPES, 200
    monkeypatch.setattr(github, "HTTPSConnection", _GitHubUser)
    return _GitHubUser


def test_github_import_records_login_id_and_scopes_without_echo(
    service, github_api, caplog
):
    start, root, _ = service
    with start() as client:
        code, out, err = _import(GITHUB_CANARY, "github")
        assert (code, err) == (0, "")
        assert out == "accounts: github connected as octo-user (status connected)\n"
        [(host, method, path, headers)] = github_api.requests
        assert (host, method, path) == ("api.github.com", "GET", "/user")
        assert headers["Authorization"] == f"Bearer {GITHUB_CANARY}"

        listed = client.get("/accounts/api/connections")
        assert GITHUB_CANARY not in listed.text
        [connection] = listed.json()["connections"]
        assert connection["provider"] == "github"
        assert connection["identity"] == {"login": "octo-user", "id": 42}
        assert connection["scopes"] == sorted(s.strip() for s in FULL_SCOPES.split(","))
        # The hosted agent's git and gh ask with purpose write; activity reads.
        for client_name, purpose in (("agent", "write"), ("activity", "read")):
            grant = accounts.token(client_name, "github", purpose)
            assert grant.access_token == GITHUB_CANARY
        checks = accounts_cli.doctor_checks(root)
        assert checks[-1][:3] == ("accounts github", True, "connected")
        assert GITHUB_CANARY not in str(checks)
    for path in (root / "accounts").iterdir():
        if path.is_file():
            assert GITHUB_CANARY.encode() not in path.read_bytes(), path.name
    assert "Canary5" not in caplog.text


def test_github_import_refuses_wrong_shapes_and_missing_scopes(
    service, github_api, capsys, caplog
):
    start, root, _ = service
    with pytest.raises(SystemExit) as exit_:
        cli.parser().parse_args(["accounts-import", "github", GITHUB_CANARY])
    assert exit_.value.code == 2
    with start() as client:
        for value in ("ghx_" + "Canary5" * 6, GITHUB_CANARY + " extra", CANARY):
            code, out, err = _import(value, "github")
            assert code == 1 and out == "" and "wrong shape" in err
        assert github_api.requests == [], "a wrong shape never reaches GitHub"
        github_api.scopes = "repo, workflow"
        code, out, err = _import(GITHUB_CANARY, "github")
        assert code == 1 and "lacks a needed scope" in err and "admin:org_hook" in err
        github_api.scopes, github_api.status = FULL_SCOPES, 401
        code, out, err = _import(GITHUB_CANARY, "github")
        assert code == 1 and "GitHub rejected the value" in err
        assert client.get("/accounts/api/connections").json()["connections"] == []
    captured = capsys.readouterr()
    assert "Canary5" not in captured.out + captured.err + caplog.text
    assert [row["outcome"] for row in _grants(root)] == [
        "invalid_shape",
        "invalid_shape",
        "invalid_shape",
        "missing_scopes",
        "rejected",
    ]


def test_a_secret_the_key_cannot_open_is_unavailable_and_audited(service, caplog):
    start, root, _ = service
    with start():
        assert _import(CANARY)[0] == 0
        # A database restored on another host: its secrets were sealed under another key.
        accounts_app.vault.key = bytes(32)
        with pytest.raises(accounts.Unavailable) as unavailable:
            accounts.token("activity", "linear")
        assert unavailable.value.code == "unavailable"
    rows = _grants(root)
    assert [(row["client"], row["outcome"]) for row in rows] == [
        ("accounts-cli", "imported"),
        ("activity", "unavailable"),
    ]
    assert CANARY not in caplog.text


def test_webhook_secrets_go_to_activity_only_with_the_previous_for_a_day(
    service, github_api
):
    start, _, _ = service
    with start() as client:
        assert _import(GITHUB_CANARY, "github")[0] == 0
        [connection] = client.get("/accounts/api/connections").json()["connections"]
        rotate = f"/accounts/api/connections/{connection['id']}/webhook-secret"
        assert client.post(rotate).status_code == 204
        [first] = accounts.webhook_secrets("activity", "github")
        assert client.post(rotate).status_code == 204
        current, previous = accounts.webhook_secrets("activity", "github")
        assert previous == first and current != first and len(current) == 64
        with pytest.raises(accounts.Refused):
            accounts.webhook_secrets("agent", "github")
        listed = client.get("/accounts/api/connections").text
        assert current.decode() not in listed and first.decode() not in listed


ORIGIN = "https://host.example.ts.net:10000"
URL = "https://host.example.ts.net:8443/webhooks/github"


class _StandInGitHub:
    """api.github.com for the hook reconcile: orgs, repos, hooks, deliveries, and
    every write it was asked for."""

    def __init__(self):
        self.memberships = [
            {"organization": {"login": "own-org"}, "role": "admin", "state": "active"},
            {"organization": {"login": "member-org"}, "role": "member"},
        ]
        admin, read = {"admin": True}, {"admin": False}
        self.repos = [
            {"full_name": "own-org/covered", "permissions": admin},
            {"full_name": "octo-user/mine", "permissions": admin},
            {"full_name": "member-org/drifted", "permissions": admin},
            {"full_name": "member-org/readonly", "permissions": read},
            {"full_name": "octo-user/old", "permissions": admin, "archived": True},
        ]
        foreign = {
            "id": 1,
            "active": True,
            "events": ["push"],
            "config": {"url": "https://ci.example.com/hook", "content_type": "json"},
        }
        drifted = {
            "id": 2,
            "active": False,
            "events": ["push"],
            "config": {"url": URL, "content_type": "form", "insecure_ssl": "0"},
        }
        self.hooks = {
            "/orgs/own-org": [],
            "/repos/octo-user/mine": [foreign],
            "/repos/member-org/drifted": [drifted],
        }
        self.deliveries: dict[int, list[dict]] = {}
        self.writes: list[tuple[str, str, dict | None]] = []
        self.next_id = 100

    def answer(self, method, path, body):
        route = path.split("?", 1)[0]
        if route == "/user/memberships/orgs":
            return 200, self.memberships
        if route == "/user/repos":
            return 200, self.repos
        self.writes += [(method, route, body)] if method != "GET" else []
        base, _, rest = route.partition("/hooks")
        hooks = self.hooks[base]
        if method == "GET" and rest == "":
            return 200, hooks
        if method == "POST" and rest == "":
            self.next_id += 1
            hooks.append({"id": self.next_id} | body)
            return 201, hooks[-1]
        hook_id, _, tail = rest.removeprefix("/").partition("/")
        hook = next(h for h in hooks if h["id"] == int(hook_id))
        if method == "PATCH":
            hook.update(body)
            return 200, hook
        if method == "GET" and tail == "deliveries":
            return 200, self.deliveries.get(hook["id"], [])
        if method == "POST" and tail.endswith("/attempts"):
            return 202, {}
        if method == "POST" and tail == "pings":
            return 204, None
        raise AssertionError(f"unexpected {method} {route}")

    def connection(self, host, timeout):
        api = self

        class Connection:
            def request(self, method, path, body=None, headers=None):
                assert host == "api.github.com" and headers["Authorization"]
                self.reply = api.answer(
                    method, path, json.loads(body) if body else None
                )

            def getresponse(self):
                status, payload = self.reply

                class Response(io.BytesIO):
                    def getheader(self, name):
                        return None

                response = Response(json.dumps(payload).encode())
                response.status = status
                return response

            def close(self):
                pass

        return Connection()


def _connected(monkeypatch, tmp_path):
    """A stand-in GitHub and one saved GitHub connection: (stand-in, key, connection)."""
    from nm_svc_accounts import store

    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", ORIGIN)
    stand_in = _StandInGitHub()
    monkeypatch.setattr(github, "HTTPSConnection", stand_in.connection)
    store.initialize()
    key = bytes(range(32))
    saved = store.save_connection(
        key,
        provider="github",
        account="octo-user",
        account_id="42",
        identity={"login": "octo-user", "id": 42},
        scopes=[],
        secrets_by_kind={"classic": GITHUB_CANARY},
    )
    return stand_in, key, store.get_connection(saved["id"])


def test_reconcile_creates_patches_ignores_foreign_hooks_and_redelivers(
    monkeypatch, tmp_path
):
    from nm_svc_accounts import github_hooks, store

    stand_in, key, connection = _connected(monkeypatch, tmp_path)
    summary = github_hooks.reconcile(key, connection)
    secret = store.webhook_secret(key, connection)
    wanted = {"active": True, "events": list(github_hooks.EVENTS)}
    config = {"url": URL, "content_type": "json", "secret": secret, "insecure_ssl": "0"}
    assert stand_in.writes == [
        ("POST", "/orgs/own-org/hooks", {"name": "web"} | wanted | {"config": config}),
        (
            "POST",
            "/repos/octo-user/mine/hooks",
            {"name": "web"} | wanted | {"config": config},
        ),
        ("PATCH", "/repos/member-org/drifted/hooks/2", wanted | {"config": config}),
    ]
    assert stand_in.hooks["/repos/octo-user/mine"][0]["config"]["url"] != URL  # foreign
    assert (summary["orgs"], summary["repos"]) == (
        ["own-org"],
        ["octo-user/mine", "member-org/drifted"],
    )
    assert summary["poll"] == ["member-org/readonly"]

    # Deliveries in GitHub's window: one that succeeded; three whose every attempt
    # failed, asked for again (by the original id), however old and however often
    # already asked for, below the limit.
    stand_in.writes.clear()
    late = "2999-01-01T00:00:00Z"
    stand_in.deliveries[2] = [
        {"id": 9, "guid": "g3", "delivered_at": late, "status_code": 200},
        {
            "id": 8,
            "guid": "g2",
            "delivered_at": late,
            "status_code": 502,
            "redelivery": True,
        },
        {"id": 7, "guid": "g2", "delivered_at": late, "status_code": 502},
        {"id": 6, "guid": "g1", "delivered_at": late, "status_code": 0},
        {
            "id": 5,
            "guid": "g0",
            "delivered_at": "2000-01-01T00:00:00Z",
            "status_code": 500,
        },
    ]
    github_hooks.reconcile(key, connection)
    assert _attempts(stand_in) == [
        f"/repos/member-org/drifted/hooks/2/deliveries/{n}/attempts" for n in (7, 6, 5)
    ]
    listed = {item["id"]: item for item in store.list_connections()}[connection.id]
    assert listed["webhooks"]["ok"] == 3 and listed["webhooks"]["failing"] == 0
    assert listed["webhooks"]["last_delivery_at"] == late
    assert secret not in json.dumps(listed) and GITHUB_CANARY not in json.dumps(listed)


def _attempts(stand_in) -> list[str]:
    return [path for method, path, _ in stand_in.writes if path.endswith("/attempts")]


def test_a_delivery_missed_in_an_outage_is_redelivered_once_the_endpoint_is_back(
    monkeypatch, tmp_path
):
    """GitHub never retries. A delivery whose first redelivery also failed (the
    listener was down across a reconcile) is asked for again once a delivery to the
    hook succeeds, at most three times per delivery; while the newest delivery
    fails, the reconcile only pings the hook."""
    from nm_svc_accounts import github_hooks

    stand_in, key, connection = _connected(monkeypatch, tmp_path)
    github_hooks.reconcile(key, connection)
    at = "2026-12-01T03:00:00Z"
    down = [
        {
            "id": 7,
            "guid": "g1",
            "delivered_at": at,
            "status_code": 502,
            "redelivery": True,
        },
        {"id": 6, "guid": "g1", "delivered_at": at, "status_code": 502},
    ]
    spent = [
        {
            "id": n,
            "guid": "g0",
            "delivered_at": at,
            "status_code": 0,
            "redelivery": True,
        }
        for n in (5, 4, 3)
    ] + [{"id": 2, "guid": "g0", "delivered_at": at, "status_code": 0}]
    stand_in.deliveries[2] = down + spent
    stand_in.writes.clear()
    github_hooks.reconcile(key, connection)  # still down: no redelivery
    assert _attempts(stand_in) == []

    ok = {"id": 20, "guid": "g9", "delivered_at": at, "status_code": 200}
    stand_in.deliveries[2] = [ok, *down, *spent]
    stand_in.writes.clear()
    github_hooks.reconcile(key, connection)
    assert _attempts(stand_in) == [
        "/repos/member-org/drifted/hooks/2/deliveries/6/attempts"
    ]


def test_repos_under_a_failing_hook_go_back_to_the_poll(monkeypatch, tmp_path):
    from nm_svc_accounts import github_hooks

    stand_in, key, connection = _connected(monkeypatch, tmp_path)
    github_hooks.reconcile(key, connection)
    org_hook = stand_in.hooks["/orgs/own-org"][0]["id"]
    stand_in.deliveries[org_hook] = [
        {
            "id": 1,
            "guid": "g1",
            "delivered_at": "2026-12-01T03:00:00Z",
            "status_code": 0,
        }
    ]
    summary = github_hooks.reconcile(key, connection)
    assert summary["poll"] == ["own-org/covered", "member-org/readonly"]


def test_a_stored_hook_is_ours_by_id_and_a_cut_short_listing_deletes_nothing(
    monkeypatch, tmp_path
):
    from nm_svc_accounts import github_hooks

    stand_in, key, connection = _connected(monkeypatch, tmp_path)
    github_hooks.reconcile(key, connection)
    # The public origin moved: our stored hook is PATCHed to the new URL, not doubled.
    stand_in.hooks["/repos/member-org/drifted"][0]["config"]["url"] = "https://old/x"
    stand_in.writes.clear()
    github_hooks.reconcile(key, connection)
    assert [(m, p) for m, p, _ in stand_in.writes] == [
        ("PATCH", "/repos/member-org/drifted/hooks/2")
    ]
    assert stand_in.hooks["/repos/member-org/drifted"][0]["config"]["url"] == URL

    # A repo listing cut short at its page limit does not show octo-user/mine: its
    # hook stays, since the repo may still be wanted.
    listed = github.Api.list_all

    def cut_short(self, path, **kwargs):
        items, complete = listed(self, path, **kwargs)
        if path.startswith("/user/repos"):
            return [i for i in items if i["full_name"] != "octo-user/mine"], False
        return items, complete

    monkeypatch.setattr(github.Api, "list_all", cut_short)
    stand_in.writes.clear()
    github_hooks.reconcile(key, connection)
    assert stand_in.writes == []
    kept = {row["target"] for row in github_hooks.store.hooks(connection.id)}
    assert "repo:octo-user/mine" in kept


def test_integer_hook_ids_move_to_text_with_every_row_kept(monkeypatch, tmp_path):
    """An S10 database (hook_id INTEGER) gets a TEXT hook_id at start; GitHub's
    stored hooks stay ours by id, so the next reconcile changes nothing."""
    from nm_core.db import connect
    from nm_svc_accounts import github_hooks, store

    stand_in, key, connection = _connected(monkeypatch, tmp_path)
    github_hooks.reconcile(key, connection)
    before = store.hooks(connection.id)
    with closing(connect("accounts")) as db, db:
        db.executescript(
            """
            ALTER TABLE hooks RENAME TO hooks_new;
            CREATE TABLE hooks (
                connection_id TEXT NOT NULL REFERENCES connections (id)
                    ON DELETE CASCADE,
                target TEXT NOT NULL, hook_id INTEGER NOT NULL,
                secret_fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                last_delivery_at TEXT, reconciled_at TEXT NOT NULL,
                PRIMARY KEY (connection_id, target));
            INSERT INTO hooks SELECT * FROM hooks_new;
            DROP TABLE hooks_new;
            """
        )
        assert {type(row[0]) for row in db.execute("SELECT hook_id FROM hooks")} == {
            int
        }
    store.initialize()
    with closing(connect("accounts")) as db:
        kinds = {row[1]: row[2] for row in db.execute("PRAGMA table_info(hooks)")}
    assert kinds["hook_id"] == "TEXT"
    assert store.hooks(connection.id) == before and len(before) == 3
    stand_in.writes.clear()
    github_hooks.reconcile(key, connection)
    assert stand_in.writes == [], "a stored GitHub hook is still ours by its id"
