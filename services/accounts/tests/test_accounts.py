import hashlib
import io
import logging
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core import accounts
from nm_core.keychain import KeyLoadResult
from nm_platform import accounts_cli, cli
from nm_svc_accounts import app as accounts_app
from nm_svc_accounts import broker, linear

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

        assert (
            client.delete(f"/accounts/api/connections/{connection['id']}").status_code
            == 204
        )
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
