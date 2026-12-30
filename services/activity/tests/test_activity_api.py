from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_svc_activity import store
from nm_svc_activity.app import app
from nm_svc_activity.model import Event


def test_kind_list_combines_with_search_source_and_cursor(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    at = "2026-12-01T01:00:00Z"
    store.initialize()
    with closing(connect("activity")) as db, db:
        store.upsert_events(
            db,
            [
                Event(source, kind, title, None, None, None, at, str(i), {})
                for i, (source, kind, title) in enumerate(
                    [
                        ("github", "push", "workshop push"),
                        ("linear", "issue_closed", "workshop ticket"),
                        ("github", "issue_closed", "other issue"),
                        ("github", "issue_closed", "workshop issue"),
                        ("github", "pr_opened", "workshop PR"),
                    ]
                )
            ],
        )

    with closing(TestClient(app)) as client:  # Do not start scheduled pollers.
        route = "/activity/api/events"
        params = {
            "source": "github",
            "kind": "pr_opened,issue_closed",
            "q": "WORKSHOP",
            "limit": 1,
        }
        first = client.get(route, params=params).json()
        assert [row["title"] for row in first["events"]] == ["workshop PR"]
        second = client.get(route, params={**params, "before": first["next"]}).json()
        assert [row["title"] for row in second["events"]] == ["workshop issue"]
        assert second["next"] is None
        assert (
            client.get(route, params={"kind": "pr_opened,unknown"}).status_code == 400
        )


@pytest.mark.parametrize(
    ("kind", "external_id", "title", "extra"),
    [
        (
            "document_failed",
            "failed:doc_" + "a" * 32 + ":1",
            "Document processing failed",
            {"document_id": "doc_" + "a" * 32, "reason": "password_protected_pdf"},
        ),
        (
            "expiry_due",
            "expiry:doc_" + "b" * 32 + ":2:30d",
            "Document expiry reminder due",
            {
                "document_id": "doc_" + "b" * 32,
                "category": "passport",
                "expiry_date": "2027-01-30",
                "threshold": "30d",
            },
        ),
        (
            "tax_packet_due",
            "tax:2026",
            "Annual tax packet due",
            {
                "tax_year": 2026,
                "included_count": 5,
                "needs_review_count": 1,
                "unassigned_count": 0,
            },
        ),
    ],
)
def test_documents_ingest_kinds_dedupe_and_filter(
    tmp_path, monkeypatch, kind, external_id, title, extra
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    payload = {
        "source": "documents",
        "kind": kind,
        "title": title,
        "occurred_at": "2027-01-10T14:00:00.000000Z",
        "external_id": external_id,
        "extra": extra,
    }
    with closing(TestClient(app)) as client:
        route = "/activity/api/events"
        first = client.post(route, json=payload)
        duplicate = client.post(route, json={**payload, "title": "ignored"})
        assert first.status_code == duplicate.status_code == 200
        assert first.headers["cache-control"] == "no-store"
        assert first.json()["created"] is True
        assert duplicate.json() == {"id": first.json()["id"], "created": False}

        listed = client.get(
            route, params={"source": "documents", "kind": kind, "after": 0}
        )
        assert listed.status_code == 200
        assert listed.headers["cache-control"] == "no-store"
        [event] = listed.json()["events"]
        assert event["source"] == "documents"
        assert event["kind"] == kind
        assert event["external_id"] == external_id
        assert event["extra"] == extra


@pytest.mark.parametrize(
    "body",
    [
        {"source": "documents", "kind": "unknown_kind"},
        {"source": "agent", "kind": "expiry_due"},
        {"source": "schedule", "kind": "document_failed"},
        {
            "source": "documents",
            "kind": "tax_packet_due",
            "extra": {"nested": {"a": 1}},
        },
    ],
)
def test_documents_ingest_rejects_invalid_kind_source_or_extra(
    tmp_path, monkeypatch, body
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    base = {
        "source": "documents",
        "kind": "expiry_due",
        "title": "Document expiry reminder due",
        "occurred_at": "2027-01-10T14:00:00.000000Z",
        "external_id": "expiry:doc_" + "c" * 32 + ":1:7d",
        "extra": {"document_id": "doc_" + "c" * 32},
    }
    with closing(TestClient(app)) as client:
        resp = client.post("/activity/api/events", json={**base, **body})
        assert resp.status_code == 422


def test_sources_lists_the_extra_keys_of_each_kind(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    with closing(TestClient(app)) as client:  # Do not start scheduled pollers.
        body = client.get("/activity/api/sources").json()
    keys = body["extra_keys"]
    assert keys["github"]["ci_completed"] == [
        "repo",
        "workflow",
        "run_id",
        "attempt",
        "head_sha",
        "branch",
        "event",
        "conclusion",
        "pr",
    ]
    assert "trusted_author" in keys["github"]["comment"]
    assert keys["neenmachine"]["ticket_status_changed"] == [
        "ticket",
        "project",
        "from_status",
        "to_status",
    ]
    # Every documented kind belongs to its source.
    for source, kinds in keys.items():
        assert set(kinds) <= set(body["kinds"][source])


def test_mcp_ingest_keeps_its_scope_for_watcher_filters(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    payload = {
        "source": "mcp",
        "kind": "credential_failed",
        "title": "MCP upstream credential failed",
        "scope": "linear",
        "occurred_at": "2027-01-10T14:00:00+00:00",
        "external_id": "credential_failed/linear/2027-01-10T14",
        "extra": {},
    }
    with closing(TestClient(app)) as client:
        route = "/activity/api/events"
        assert client.post(route, json=payload).json()["created"] is True
        listed = client.get(route, params={"source": "mcp", "scope": "linear"})
        [event] = listed.json()["events"]
        assert (event["kind"], event["scope"]) == ("credential_failed", "linear")
        # A secret-shaped scope is stored redacted, like every stored text.
        secret = {**payload, "external_id": "x", "scope": "ghp_" + "a" * 30}
        assert client.post(route, json=secret).status_code == 200
        [event] = client.get(route, params={"scope": "[redacted]"}).json()["events"]
        assert event["title"] == "MCP upstream credential failed"
