from contextlib import closing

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
