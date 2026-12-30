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
