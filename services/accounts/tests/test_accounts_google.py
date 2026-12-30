"""Google in accounts (NM-305 S13): OAuth start and callback, token refresh, the
client import, and Calendar channel renewal, all against a stand-in Google."""

import base64
import hashlib
import io
import json
import logging
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient
from nm_core import accounts, google_api
from nm_core.keychain import KeyLoadResult
from nm_platform import accounts_cli, cli
from nm_svc_accounts import app as accounts_app
from nm_svc_accounts import broker, google, store

CLIENT_ID = "1234-abcdef.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-ClientCanary" + "9" * 12
ACCESS = "ya29.AccessCanary" + "1" * 20
REFRESHED = "ya29.RefreshedCanary" + "2" * 20
REFRESH = "1//RefreshCanary" + "3" * 20
EMAIL = "sam@example.invalid"
ORIGIN = "https://machine.example.ts.net"


class Keychain:
    key = None

    def load_master_key(self):
        if self.key is None:
            return KeyLoadResult("key_missing")
        return KeyLoadResult("ok", self.key)

    def store_master_key(self, master_key):
        self.key = master_key
        return "ok"


def _id_token(claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return f"e30.{body.decode()}.sig"


class StandInGoogle:
    """Routes `google_api.send` by method and path; records every call."""

    def __init__(self):
        self.calls = []
        self.calendars = ["primary"]
        self.refuse_watch = None
        self.refuse_calendars = {}  # calendar id -> Google's reason
        self.granted = " ".join(google.SCOPES)
        self.challenges = []
        self.watched = 0

    def __call__(self, method, url, headers, body):
        parts = urlsplit(url)
        form = parse_qs(body.decode()) if body and b"=" in body[:200] else {}
        data = json.loads(body) if body and body[:1] == b"{" else {}
        self.calls.append((method, parts.path, form or data))
        if parts.path == "/token":
            return self._token(form)
        if parts.path.endswith("/users/me/calendarList") and method == "GET":
            items = [{"id": cal} for cal in self.calendars]
            return 200, json.dumps({"items": items}).encode()
        if parts.path.endswith("/watch"):
            calendar = unquote(parts.path.split("/calendars/")[-1].split("/")[0])
            reason = self.refuse_watch or (
                "/calendars/" in parts.path and self.refuse_calendars.get(calendar)
            )
            if reason:
                error = {"error": {"errors": [{"reason": reason}]}}
                return 400, json.dumps(error).encode()
            self.watched += 1
            expires = datetime.now(UTC) + timedelta(days=4)
            return 200, json.dumps(
                {
                    "id": data["id"],
                    "resourceId": f"res-{self.watched}",
                    "expiration": str(int(expires.timestamp() * 1000)),
                }
            ).encode()
        if parts.path.endswith("/channels/stop") or parts.path == "/revoke":
            return 204, b""
        return 404, b""

    def _token(self, form):
        grant = form["grant_type"][0]
        if grant == "refresh_token":
            assert form["refresh_token"] == [REFRESH]
            body = {"access_token": REFRESHED, "expires_in": 3599}
            return 200, json.dumps(body).encode()
        if form["code"] == ["nm-client-check"]:
            return 400, b'{"error": "invalid_grant"}'
        verifier = form["code_verifier"][0]
        digest = hashlib.sha256(verifier.encode()).digest()
        self.challenges.append(base64.urlsafe_b64encode(digest).rstrip(b"=").decode())
        assert form["client_secret"] == [CLIENT_SECRET]
        assert form["redirect_uri"] == [f"{ORIGIN}{google.CALLBACK_PATH}"]
        body = {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_in": 3599,
            "scope": self.granted,
            "id_token": _id_token({"email": EMAIL, "sub": "1077"}),
        }
        return 200, json.dumps(body).encode()


@pytest.fixture
def stand_in(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    root = Path(tempfile.mkdtemp(prefix="nm-goog-"))
    monkeypatch.setenv("NM_DATA_DIR", str(root))
    monkeypatch.setenv("NM_PAGES_ORIGIN", f"{ORIGIN}:10000")
    fake = StandInGoogle()
    monkeypatch.setattr(google_api, "send", fake)
    monkeypatch.setattr(accounts_app, "vault", broker.Vault(Keychain()))
    accounts._cache.clear()
    yield fake, root
    accounts._cache.clear()
    shutil.rmtree(root, ignore_errors=True)


def _import_client(value=f"{CLIENT_ID} {CLIENT_SECRET}"):
    out, err = io.StringIO(), io.StringIO()
    code = accounts_cli.run_import(
        "google-client", read=lambda _: value, out=out, err=err
    )
    return code, out.getvalue(), err.getvalue()


def _start(client):
    response = client.post("/accounts/api/connect/google")
    assert response.status_code == 200
    query = parse_qs(urlsplit(response.json()["authorize_url"]).query)
    cookie = response.headers["set-cookie"]
    value = cookie.split(";")[0].split("=", 1)[1]
    return query, cookie, value


def _callback(client, state, cookie, code="auth-code"):
    response = client.get(
        google.CALLBACK_PATH,
        params={"state": state, "code": code},
        headers={"Cookie": f"{google.COOKIE}={cookie}"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return response


def _db(root):
    db = sqlite3.connect(root / "accounts" / "accounts.db")
    db.row_factory = sqlite3.Row
    return closing(db)


def test_oauth_state_is_one_use_bound_to_its_cookie_and_never_leaks(stand_in, caplog):
    fake, root = stand_in
    with TestClient(accounts_app.app) as client:
        assert _import_client() == (
            0,
            "accounts: google client stored; open /accounts and press connect google\n",
            "",
        )
        page = client.get("/accounts/api/connections").json()["google"]
        assert page == {
            "client": True,
            "redirect_uri": f"{ORIGIN}/accounts/api/oauth/google/callback",
            "scopes": list(google.GRANTS),
        }

        query, cookie, value = _start(client)
        assert {
            key: query[key][0]
            for key in (
                "client_id",
                "redirect_uri",
                "access_type",
                "prompt",
                "code_challenge_method",
            )
        } == {
            "client_id": CLIENT_ID,
            "redirect_uri": f"{ORIGIN}{google.CALLBACK_PATH}",
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge_method": "S256",
        }
        assert query["scope"][0].split() == list(google.SCOPES)
        assert len(base64.urlsafe_b64decode(query["state"][0] + "=")) == 32
        cookie_flags = cookie.lower()
        assert "httponly" in cookie_flags and "samesite=lax" in cookie_flags
        assert f"path={google.CALLBACK_PATH}" in cookie_flags

        # A wrong cookie fails and uses the state up: the right one then fails too.
        wrong = _callback(client, query["state"][0], "not-the-cookie")
        assert wrong.headers["location"] == "/accounts?error=google_state"
        used = _callback(client, query["state"][0], value)
        assert used.headers["location"] == "/accounts?error=google_state"

        # An expired state fails.
        query, _, value = _start(client)
        with _db(root) as db, db:
            db.execute("UPDATE oauth_states SET expires_at = '2000-01-01T00:00:00Z'")
        expired = _callback(client, query["state"][0], value)
        assert expired.headers["location"] == "/accounts?error=google_expired"

        # The right cookie connects; the PKCE verifier sent matches the challenge.
        query, _, value = _start(client)
        done = _callback(client, query["state"][0], value)
        assert done.headers["location"] == "/accounts?connected=google"
        assert fake.challenges == [query["code_challenge"][0]]
        replay = _callback(client, query["state"][0], value)
        assert replay.headers["location"] == "/accounts?error=google_state"
        for response in (done, replay):
            seen = response.text + json.dumps(dict(response.headers))
            assert ACCESS not in seen and REFRESH not in seen

        listed = client.get("/accounts/api/connections")
        [connection] = listed.json()["connections"]
        assert (connection["provider"], connection["account"]) == ("google", EMAIL)
        assert "https://mail.google.com/" in connection["scopes"]
        assert connection["expires_at"] is not None
        for secret in (ACCESS, REFRESH, CLIENT_SECRET):
            assert secret not in listed.text

        # The broker hands out the access token, and refreshes it near expiry.
        grant = accounts.token("activity", "google", "read", account=EMAIL)
        assert grant.access_token == ACCESS
        soon = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
        with _db(root) as db, db:
            db.execute("UPDATE connections SET expires_at = ?", (soon,))
        accounts._cache.clear()
        grant = accounts.token("mcp-gateway", "google", "write", account=EMAIL)
        assert grant.access_token == REFRESHED
        assert datetime.fromisoformat(grant.expires_at) > datetime.now(UTC) + timedelta(
            minutes=50
        )

    for path in (root / "accounts").iterdir():
        if path.is_file():
            data = path.read_bytes()
            for secret in (ACCESS, REFRESH, REFRESHED, CLIENT_SECRET):
                assert secret.encode() not in data, path.name
    for secret in (ACCESS, REFRESH, REFRESHED, CLIENT_SECRET):
        assert secret not in caplog.text


def test_client_import_refuses_argv_and_wrong_shapes_without_echo(stand_in, capsys):
    fake, _ = stand_in
    for argv in (
        ["accounts-import", "google-client", CLIENT_SECRET],
        ["accounts-import", "google-client", CLIENT_ID, CLIENT_SECRET],
    ):
        with pytest.raises(SystemExit) as exit_:
            cli.parser().parse_args(argv)
        assert exit_.value.code == 2
    captured = capsys.readouterr()
    assert "ClientCanary" not in captured.out + captured.err
    with TestClient(accounts_app.app):
        for value in (CLIENT_SECRET, f"not-a-client {CLIENT_SECRET}", CLIENT_ID):
            code, out, err = _import_client(value)
            assert code == 1 and out == ""
            assert "wrong shape" in err and "ClientCanary" not in err
    assert fake.calls == []


def _channels(root):
    with _db(root) as db:
        return {
            row["channel_id"]: row["calendar_id"]
            for row in db.execute("SELECT * FROM google_channels")
        }


def test_channels_renew_with_overlap_follow_the_calendar_list_and_stop(stand_in):
    fake, root = stand_in
    with TestClient(accounts_app.app) as client:
        assert _import_client()[0] == 0
        key = accounts_app.vault.key
        saved = store.save_connection(
            key,
            provider="google",
            account=EMAIL,
            account_id="1077",
            identity={"email": EMAIL},
            scopes=list(google.SCOPES),
            secrets_by_kind={"access": ACCESS, "refresh": REFRESH},
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        google.reconcile(key, saved["id"])
        first = _channels(root)
        assert sorted(first.values()) == ["", "primary"]
        assert fake.calls[-1][1].endswith("/calendars/primary/events/watch")
        assert fake.calls[-2][1].endswith("/users/me/calendarList/watch")
        address = fake.calls[-1][2]["address"]
        assert address == f"{ORIGIN}:8443/webhooks/google"
        secrets = accounts.request("GET", "/v1/webhook-secrets/google", "activity")
        rows = {row["channel"]: row for row in secrets["secrets"]}
        assert set(rows) == set(first)
        assert {row["account"] for row in rows.values()} == {EMAIL}
        assert len({row["current"] for row in rows.values()}) == 2

        # Not yet due: nothing changes.
        fake.calls.clear()
        google.reconcile(key, saved["id"])
        assert _channels(root) == first
        assert [path for _, path, _ in fake.calls if "watch" in path] == []

        # Past 75% of the lifetime: the new channel first; the old one stays until
        # the new one is HANDOVER old (activity loads its token meanwhile).
        with _db(root) as db, db:
            db.execute("UPDATE google_channels SET renew_at = '2000-01-01T00:00:00Z'")
        fake.calls.clear()
        google.reconcile(key, saved["id"])
        both = _channels(root)
        assert set(first) < set(both) and len(both) == 4
        assert not [path for _, path, _ in fake.calls if path.endswith("/stop")]
        google.reconcile(key, saved["id"])  # too early: nothing stops
        assert _channels(root) == both
        with _db(root) as db, db:
            db.execute(
                "UPDATE google_channels SET created_at = '2000-01-02T00:00:00Z'"
                " WHERE renew_at > '2000-01-01T00:00:00Z'"
            )
        google.reconcile(key, saved["id"])
        second = _channels(root)
        assert sorted(second.values()) == ["", "primary"]
        assert not set(second) & set(first)
        steps = [
            ("watch", body["id"]) if path.endswith("/watch") else ("stop", body["id"])
            for _, path, body in fake.calls
            if path.endswith(("/watch", "/channels/stop"))
        ]
        old_by_calendar = {calendar: channel for channel, calendar in first.items()}
        for channel, calendar in second.items():
            old = old_by_calendar[calendar]
            assert steps.index(("watch", channel)) < steps.index(("stop", old))

        # A new calendar on the list gets its channel; a refused watch is a state.
        fake.calendars = ["primary", "team"]
        google.reconcile(key, saved["id"])
        assert sorted(_channels(root).values()) == ["", "primary", "team"]
        fake.calendars = ["primary", "team", "rejected"]
        fake.refuse_watch = "push.webhookUrlNotHttps"
        google.reconcile(key, saved["id"])
        [listed] = client.get("/accounts/api/connections").json()["connections"]
        assert listed["push"]["state"] == "ok"
        assert listed["push"]["poll_only"] == ["rejected"]
        # The calendar list's own watch refused: the address is refused.
        with _db(root) as db, db:
            db.execute("UPDATE google_channels SET renew_at = '2000-01-01T00:00:00Z'")
        google.reconcile(key, saved["id"])
        [listed] = client.get("/accounts/api/connections").json()["connections"]
        assert listed["push"]["state"] == "failed"
        assert listed["push"]["error"] == "push.webhookUrlNotHttps"
        assert listed["push"]["calendars"] == 3

        # Disconnect stops every channel and revokes the grant.
        live = set(_channels(root))
        fake.calls.clear()
        gone = client.delete(f"/accounts/api/connections/{saved['id']}")
        assert (gone.status_code, gone.json()) == (200, {"notice": None})
        stopped = {
            body["id"]
            for _, path, body in fake.calls
            if path.endswith("/channels/stop")
        }
        assert stopped == live
        assert any(path == "/revoke" for _, path, _ in fake.calls)
        assert _channels(root) == {}


def _connect(key):
    return store.save_connection(
        key,
        provider="google",
        account=EMAIL,
        account_id="1077",
        identity={"email": EMAIL},
        scopes=list(google.SCOPES),
        secrets_by_kind={"access": ACCESS, "refresh": REFRESH},
        expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    )


def test_one_calendar_refusing_push_leaves_the_others_on_push(stand_in):
    """Holiday, birthday, and contacts calendars refuse `events.watch`: that one
    calendar is read by polling; every later calendar still gets its channel."""
    fake, root = stand_in
    contacts = "addressbook#contacts@group.v.calendar.google.com"
    fake.calendars = [contacts, "primary"]
    fake.refuse_calendars = {contacts: "pushNotSupportedForRequestedResource"}
    with TestClient(accounts_app.app) as client:
        assert _import_client()[0] == 0
        saved = _connect(accounts_app.vault.key)
        google.reconcile(accounts_app.vault.key, saved["id"])
        assert sorted(_channels(root).values()) == ["", "primary"]
        [listed] = client.get("/accounts/api/connections").json()["connections"]
        assert listed["push"]["state"] == "ok"
        assert listed["push"]["poll_only"] == [contacts]


def test_consent_without_every_scope_is_saved_as_missing_scopes(stand_in):
    """Granular consent can leave Gmail out: the row says so and names the scope."""
    fake, _ = stand_in
    fake.granted = (
        "openid https://www.googleapis.com/auth/userinfo.email"
        " https://www.googleapis.com/auth/calendar"
    )
    with TestClient(accounts_app.app) as client:
        assert _import_client()[0] == 0
        query, _, value = _start(client)
        answer = _callback(client, query["state"][0], value)
        assert answer.headers["location"] == "/accounts?error=google_missing_scopes"
        [listed] = client.get("/accounts/api/connections").json()["connections"]
        assert listed["status"] == "missing_scopes"
        assert listed["missing_scopes"] == [
            "https://mail.google.com/",
            "https://www.googleapis.com/auth/gmail.settings.basic",
            "https://www.googleapis.com/auth/drive",
        ]
        with pytest.raises(store.NotConnected):  # no caller gets its token
            store.select_connection("google", None)


def test_a_consent_with_only_the_broad_scopes_is_connected(stand_in):
    """Google may leave out the narrow scopes a broad one covers (`drive.file`
    under `drive`): they add no access, so the account connects and keeps its
    token, and a reconnect of a working account never loses it."""
    fake, _ = stand_in
    fake.granted = (
        "openid https://www.googleapis.com/auth/userinfo.email"
        " https://mail.google.com/"
        " https://www.googleapis.com/auth/gmail.settings.basic"
        " https://www.googleapis.com/auth/calendar"
        " https://www.googleapis.com/auth/drive"
    )
    with TestClient(accounts_app.app) as client:
        assert _import_client()[0] == 0
        query, _, value = _start(client)
        assert query["scope"][0].split() == list(google.SCOPES)  # still asks all
        answer = _callback(client, query["state"][0], value)
        assert answer.headers["location"] == "/accounts?connected=google"
        [listed] = client.get("/accounts/api/connections").json()["connections"]
        assert listed["status"] == "connected"
        assert "missing_scopes" not in listed
        assert store.select_connection("google", None).account == EMAIL


def test_a_consent_without_drive_is_saved_as_missing_scopes(stand_in):
    fake, _ = stand_in
    fake.granted = (
        "openid https://www.googleapis.com/auth/userinfo.email"
        " https://mail.google.com/"
        " https://www.googleapis.com/auth/gmail.settings.basic"
        " https://www.googleapis.com/auth/calendar"
        " https://www.googleapis.com/auth/drive.file"
    )
    with TestClient(accounts_app.app) as client:
        assert _import_client()[0] == 0
        query, _, value = _start(client)
        answer = _callback(client, query["state"][0], value)
        assert answer.headers["location"] == "/accounts?error=google_missing_scopes"
        [listed] = client.get("/accounts/api/connections").json()["connections"]
        assert listed["status"] == "missing_scopes"
        assert listed["missing_scopes"] == ["https://www.googleapis.com/auth/drive"]


def test_a_grant_from_before_drive_keeps_its_token_and_asks_for_a_reconnect(
    stand_in,
):
    """A connection made before Drive joined the grants is listed with the scopes
    it lacks (the page offers a reconnect) and still serves Gmail and Calendar."""
    with TestClient(accounts_app.app) as client:
        assert _import_client()[0] == 0
        old = [
            "https://mail.google.com/",
            "https://www.googleapis.com/auth/gmail.settings.basic",
            "https://www.googleapis.com/auth/calendar",
        ]
        store.save_connection(
            accounts_app.vault.key,
            provider="google",
            account=EMAIL,
            account_id="1077",
            identity={"email": EMAIL},
            scopes=old,
            secrets_by_kind={"access": ACCESS, "refresh": REFRESH},
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        [listed] = client.get("/accounts/api/connections").json()["connections"]
        assert listed["status"] == "connected"
        assert "https://www.googleapis.com/auth/drive" in listed["missing_scopes"]
        assert listed["missing_scopes"] == ["https://www.googleapis.com/auth/drive"]
        assert store.select_connection("google", None).account == EMAIL
