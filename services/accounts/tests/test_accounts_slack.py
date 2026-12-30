import io
import json
import logging
import shutil
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from nm_core import accounts
from nm_core.keychain import KeyLoadResult
from nm_platform import accounts_cli, cli
from nm_svc_accounts import app as accounts_app
from nm_svc_accounts import broker, slack_app, slack_manifest

# Shaped like Slack tokens; planted to prove none leaves the broker or the vault.
CONFIG = "xoxe-1-" + "Cfg9Canary" * 4
USER_TOKEN = "xoxe.xoxp-1-" + "Usr9Canary" * 4
USER_REFRESH = "xoxe-1-" + "Ref9Canary" * 4
SIGNING = "Sign9Canary" * 3
CLIENT_SECRET = "Client9Canary" * 3
CANARIES = ("Cfg9Canary", "Usr9Canary", "Ref9Canary", "Sign9Canary", "Client9Canary")


class FakeKeychain:
    def __init__(self):
        self.key = None

    def load_master_key(self):
        return (
            KeyLoadResult("ok", self.key) if self.key else KeyLoadResult("key_missing")
        )

    def check_presence(self):
        return "present" if self.key else "key_missing"

    def store_master_key(self, master_key):
        self.key = master_key
        return "ok"


class StandInSlack:
    """The Slack Web API as accounts uses it; records each call in order."""

    def __init__(self):
        self.calls: list[tuple[str, dict, str | None]] = []
        self.rotations = 0
        self.refused: set[str] = set()  # methods that answer an error

    def __call__(self, method, params, *, token=None):
        self.calls.append((method, params, token))
        if method in self.refused:
            raise slack_app.SlackError("internal_error")
        if method == "tooling.tokens.rotate":
            self.rotations += 1
            return {
                "ok": True,
                "token": f"xoxe.xoxp-1-config{self.rotations}",
                "refresh_token": f"xoxe-1-{'r' * 30}{self.rotations}",
                "team_id": "TALPHA",
                "user_id": "UME",
                "exp": 4102444800,
            }
        if method == "apps.manifest.validate":
            return {"ok": True}
        if method == "apps.manifest.create":
            return {
                "ok": True,
                "app_id": "AAPPA",
                "credentials": {
                    "client_id": "111.222",
                    "client_secret": CLIENT_SECRET,
                    "signing_secret": SIGNING,
                },
            }
        if method == "apps.manifest.export":
            return {"ok": True, "manifest": {}}
        if method == "oauth.v2.access" and "code" in params:
            return {
                "ok": True,
                "authed_user": {
                    "id": "UME",
                    "scope": "chat:write,channels:history",
                    "access_token": USER_TOKEN,
                    "refresh_token": USER_REFRESH,
                    "expires_in": 43200,
                    "token_type": "user",
                },
                "team": {"id": "TALPHA", "name": "Alpha"},
            }
        if method == "oauth.v2.access":  # a refresh
            return {
                "ok": True,
                "access_token": USER_TOKEN + "2",
                "refresh_token": USER_REFRESH + "2",
                "expires_in": 43200,
            }
        if method == "auth.test":
            return {
                "ok": True,
                "user_id": "UME",
                "user": "me",
                "url": "https://alpha.slack.com/",
            }
        return {"ok": True}

    def methods(self):
        return [method for method, _, _ in self.calls]


@pytest.fixture
def slack(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    root = Path(tempfile.mkdtemp(prefix="nm-slk-"))
    monkeypatch.setenv("NM_DATA_DIR", str(root))
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://machine.example.ts.net:10000")
    api = StandInSlack()
    monkeypatch.setattr(slack_app, "call", api)
    monkeypatch.setattr(slack_app, "PROBE_SECONDS", 0)
    # The background reconcile runs inline, so the order is observable.
    monkeypatch.setattr(slack_app, "start_reconcile", slack_app.reconcile)
    monkeypatch.setattr(accounts_app, "vault", broker.Vault(FakeKeychain()))
    accounts._cache.clear()
    with TestClient(accounts_app.app, base_url="https://testserver") as client:
        yield api, client, monkeypatch
    accounts._cache.clear()
    shutil.rmtree(root, ignore_errors=True)


def _import(value):
    out, err = io.StringIO(), io.StringIO()
    code = accounts_cli.run_import(
        "slack-config", read=lambda _: value, out=out, err=err
    )
    return code, out.getvalue(), err.getvalue()


def test_app_is_created_then_events_added_once_the_listener_has_its_secret(slack):
    api, client, monkeypatch = slack
    probes = []

    def probe(secret):
        # At the probe the signing secret is already live in the broker for activity.
        rows = accounts.request("GET", "/v1/webhook-secrets/slack", "activity")[
            "secrets"
        ]
        probes.append(
            (secret, [(row["account"], row["app_id"], row["current"]) for row in rows])
        )
        return len(probes) == 2  # the listener answers on the second try

    monkeypatch.setattr(slack_app, "probe", probe)
    code, out, err = _import(CONFIG)
    assert (code, err) == (0, "")
    assert "TALPHA is app ready" in out
    assert api.methods() == [
        "tooling.tokens.rotate",
        "apps.manifest.validate",
        "apps.manifest.create",
        "apps.manifest.export",
        "apps.manifest.validate",
        "apps.manifest.update",
    ]
    assert api.calls[0][1] == {"refresh_token": CONFIG}
    created = json.loads(api.calls[2][1]["manifest"])
    assert "event_subscriptions" not in created["settings"]
    assert created["oauth_config"]["redirect_urls"] == [
        "https://machine.example.ts.net/accounts/api/oauth/slack/callback"
    ]
    assert "chat:write" in created["oauth_config"]["scopes"]["user"]
    assert probes == [(SIGNING, [("TALPHA", "AAPPA", SIGNING)])] * 2
    updated = json.loads(api.calls[5][1]["manifest"])
    assert updated["settings"]["event_subscriptions"]["request_url"] == (
        "https://machine.example.ts.net:8443/webhooks/slack"
    )
    # The configuration token from the rotation (sealed), never the pasted one.
    assert {token for _, _, token in api.calls[1:]} == {"xoxe.xoxp-1-config1"}
    [row] = client.get("/accounts/api/connections").json()["connections"]
    assert (row["status"], row["identity"]["events"]) == ("app_ready", "on")
    assert not any(canary in json.dumps(row) for canary in CANARIES)


def test_oauth_state_is_one_use_and_no_token_leaks(slack, caplog):
    api, client, monkeypatch = slack
    monkeypatch.setattr(slack_app, "probe", lambda _secret: True)
    assert _import(CONFIG)[0] == 0
    [row] = client.get("/accounts/api/connections").json()["connections"]

    started = client.post(f"/accounts/api/connect/slack/{row['id']}")
    assert started.status_code == 200
    query = parse_qs(urlsplit(started.json()["authorize_url"]).query)
    assert query["team"] == ["TALPHA"] and "chat:write" in query["user_scope"][0]
    state = query["state"][0]
    callback = "/accounts/api/oauth/slack/callback"

    # Another browser (no cookie) cannot use the state and cannot burn it.
    stranger = TestClient(accounts_app.app, base_url="https://testserver")
    bad = stranger.get(
        callback, params={"state": state, "code": "c1"}, follow_redirects=False
    )
    assert bad.headers["location"] == "/accounts?error=slack_state"
    cookie = client.cookies.get(slack_app.COOKIE)
    assert cookie
    done = client.get(
        callback, params={"state": state, "code": "c1"}, follow_redirects=False
    )
    assert (done.status_code, done.headers["location"]) == (
        303,
        "/accounts?connected=slack",
    )
    # The same browser (same cookie) cannot use it twice.
    again = TestClient(accounts_app.app, base_url="https://testserver")
    again.cookies.set(slack_app.COOKIE, cookie)
    replay = again.get(
        callback, params={"state": state, "code": "c1"}, follow_redirects=False
    )
    assert replay.headers["location"] == "/accounts?error=slack_state"
    assert [m for m in api.methods() if m == "oauth.v2.access"] == ["oauth.v2.access"]

    [row] = client.get("/accounts/api/connections").json()["connections"]
    assert (row["status"], row["account"], row["identity"]["user_id"]) == (
        "connected",
        "alpha",
        "UME",
    )
    # A token granted without the scopes the app asks for now (here: all but two)
    # keeps working, and the row asks for the reconnect that grants them.
    assert "search:read.public" in row["missing_scopes"]
    assert set(row["missing_scopes"]) == set(slack_manifest.USER_SCOPES) - {
        "chat:write",
        "channels:history",
    }
    grant = accounts.token("mcp-gateway", "slack", "write", account="alpha")
    assert grant.access_token == USER_TOKEN

    # Near expiry the broker refreshes the rotating user token, one refresh.
    slack_app.store.update_connection(
        None, row["id"], expires_at="2000-01-01T00:00:00.000000Z"
    )
    accounts._cache.clear()
    assert (
        accounts.token("activity", "slack", account="alpha").access_token
        == USER_TOKEN + "2"
    )
    assert api.calls[-1][1]["refresh_token"] == USER_REFRESH

    # Disconnect revokes the user token and deletes the app.
    gone = client.delete(f"/accounts/api/connections/{row['id']}")
    assert (gone.status_code, gone.json()) == (200, {"notice": None})
    assert api.methods()[-2:] == ["auth.revoke", "apps.manifest.delete"]

    texts = [done.text, str(done.headers), started.text, caplog.text]
    texts += [client.get("/accounts/api/connections").text]
    assert not any(canary in text for canary in CANARIES for text in texts)


def test_import_refuses_argv_and_wrong_shapes_without_echo(slack, capsys, caplog):
    api, _, _ = slack
    for argv in (
        ["accounts-import", "slack-config", CONFIG],
        ["accounts-import", CONFIG],
    ):
        with pytest.raises(SystemExit) as exit_:
            cli.parser().parse_args(argv)
        assert exit_.value.code == 2
    captured = capsys.readouterr()
    assert "Cfg9Canary" not in captured.out + captured.err
    for value in ("xoxp-" + "Cfg9Canary" * 4, "xoxe-short"):
        code, out, err = _import(value)
        assert (
            (code, out) == (1, "") and "wrong shape" in err and "Cfg9Canary" not in err
        )
    assert api.calls == []
    assert "Cfg9Canary" not in caplog.text


def test_a_disconnect_whose_app_delete_fails_tells_the_operator(slack):
    api, client, monkeypatch = slack
    monkeypatch.setattr(slack_app, "probe", lambda _secret: True)
    assert _import(CONFIG)[0] == 0
    [row] = client.get("/accounts/api/connections").json()["connections"]
    api.refused.add("apps.manifest.delete")
    gone = client.delete(f"/accounts/api/connections/{row['id']}")
    assert gone.json()["notice"] == slack_app.APP_LEFT
    assert "api.slack.com/apps" in slack_app.APP_LEFT
    assert client.get("/accounts/api/connections").json()["connections"] == []


def test_an_app_without_mcp_is_updated_and_a_refused_new_scope_is_dropped(
    slack, caplog
):
    """An app made before MCP drifts, so the reconcile updates it; a newly added
    scope Slack refuses is dropped and recorded instead of failing every update."""
    api, client, monkeypatch = slack
    monkeypatch.setattr(slack_app, "probe", lambda _secret: True)
    assert _import(CONFIG)[0] == 0
    [row] = client.get("/accounts/api/connections").json()["connections"]
    wanted = slack_manifest.manifest(events=True)
    old = json.loads(json.dumps(wanted))
    old["settings"]["is_mcp_enabled"] = False
    assert slack_manifest.drifted(old, wanted)
    assert not slack_manifest.drifted(wanted, wanted)
    omitted = json.loads(json.dumps(wanted))
    del omitted["settings"]["is_mcp_enabled"]  # an export without the key
    assert not slack_manifest.drifted(omitted, wanted)

    refused = slack_manifest.USER_SCOPES.index("search:read.users")
    stand_in = api.__call__

    def answer(method, params, *, token=None):
        if method == "apps.manifest.export":
            api.calls.append((method, params, token))
            return {"ok": True, "manifest": old}
        manifest = json.loads(params.get("manifest") or "{}")
        user = manifest.get("oauth_config", {}).get("scopes", {}).get("user", [])
        if method == "apps.manifest.validate" and "search:read.users" in user:
            api.calls.append((method, params, token))
            raise slack_app.SlackError(
                "invalid_manifest", (f"/oauth_config/scopes/user/{refused}",)
            )
        return stand_in(method, params, token=token)

    monkeypatch.setattr(slack_app, "call", answer)
    api.calls.clear()
    slack_app.reconcile(accounts_app.vault.key, row["id"])
    assert api.methods()[-3:] == [
        "apps.manifest.validate",
        "apps.manifest.validate",
        "apps.manifest.update",
    ]
    updated = json.loads(api.calls[-1][1]["manifest"])
    assert updated["settings"]["is_mcp_enabled"] is True
    assert "search:read.users" not in updated["oauth_config"]["scopes"]["user"]
    assert "search:read.public" in updated["oauth_config"]["scopes"]["user"]
    [row] = client.get("/accounts/api/connections").json()["connections"]
    assert row["identity"]["dropped_scopes"] == ["search:read.users"]
    assert row["identity"]["events"] == "on"
    assert "accounts slack: scopes refused by Slack: search:read.users" in caplog.text


def test_a_refused_core_scope_is_never_dropped(monkeypatch):
    """Only the `search:read.*` scopes may be dropped: a refused core scope such as
    `chat:write` fails validation instead of making an app that cannot write."""
    refused = slack_manifest.USER_SCOPES.index("chat:write")

    def answer(method, params, *, token=None):
        raise slack_app.SlackError(
            "invalid_manifest", (f"/oauth_config/scopes/user/{refused}",)
        )

    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://machine.example.ts.net:10000")
    monkeypatch.setattr(slack_app, "call", answer)
    with pytest.raises(slack_app.SlackError):
        slack_app._validated("xoxe-token", ())
    assert "chat:write" not in slack_manifest.DROPPABLE
    assert "search:read.users" in slack_manifest.DROPPABLE
