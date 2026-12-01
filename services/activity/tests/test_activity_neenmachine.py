from nm_svc_activity.neenmachine import _diff


def test_snapshot_transitions():
    early = "2026-11-30T09:00:00+00:00"
    failed = "2026-11-30T10:00:00+00:00"
    observed = "2026-11-30T10:05:00.000000Z"

    def snapshot(revision, health, status, at):
        return {
            "revision": revision,
            "services": [
                {
                    "name": "hello",
                    "health": {"state": health},
                    "schedule": [
                        {"name": "heartbeat", "status": status, "last_run_at": at},
                    ],
                },
            ],
        }

    before = snapshot("aaaaaaa", "up", "error", early)
    events, cursor = _diff(before, 12, 10, None, observed)
    assert events == []
    events, cursor = _diff(before, 12, 10, cursor, observed)
    assert events == []

    after = snapshot("bbbbbbb", "down", "error", failed)
    events, cursor = _diff(after, 9, 10, cursor, observed)
    assert [event.kind for event in events] == [
        "deploy",
        "service_down",
        "run_failed",
        "disk_low",
    ]
    assert events[2].occurred_at == "2026-11-30T10:00:00.000000Z"
    events, cursor = _diff(after, 8, 10, cursor, observed)
    assert events == []

    events, cursor = _diff(
        snapshot("unknown", "up", "unreadable", None), 10, 10, cursor, observed
    )
    assert [event.kind for event in events] == ["service_up"]
    events, _ = _diff(
        snapshot("bbbbbbb", "up", "error", failed),
        7,
        10,
        cursor,
        "2026-11-30T10:20:00.000000Z",
    )
    assert [event.kind for event in events] == ["disk_low"]
