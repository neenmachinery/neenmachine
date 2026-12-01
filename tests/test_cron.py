from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from nm_core.cron import parse_cron


@pytest.mark.parametrize(
    ("expression", "after", "expected"),
    [
        ("*/15 * * * *", "2024-01-01T10:15:00Z", "2024-01-01T10:30:00Z"),
        ("*/15 * * * *", "2024-01-01T23:59:59Z", "2024-01-02T00:00:00Z"),
        ("0,30 9-17/2 * * 1-5", "2024-01-05T16:30:00Z", "2024-01-05T17:00:00Z"),
        ("0 9 * * 1-5", "2024-01-05T09:00:00Z", "2024-01-08T09:00:00Z"),
        ("0 9 * * 0", "2024-01-01T00:00:00Z", "2024-01-07T09:00:00Z"),
        ("0 9 * * 7", "2024-01-01T00:00:00Z", "2024-01-07T09:00:00Z"),
        ("0 9 13 * 1", "2024-01-08T09:00:00Z", "2024-01-13T09:00:00Z"),
        ("0 9 13 * 1", "2024-01-13T09:00:00Z", "2024-01-15T09:00:00Z"),
        ("0 0 29 2 *", "2024-02-29T00:00:00Z", "2028-02-29T00:00:00Z"),
        ("0 0 31 4 1", "2024-04-01T00:00:00Z", "2024-04-08T00:00:00Z"),
        ("0 9 * * *", "2024-01-01T10:30:00+02:00", "2024-01-01T09:00:00Z"),
    ],
)
def test_next_run(expression: str, after: str, expected: str):
    result = parse_cron(expression).next_run(
        datetime.fromisoformat(after), tz=ZoneInfo("UTC")
    )
    assert result.isoformat() == datetime.fromisoformat(expected).isoformat()


@pytest.mark.parametrize(
    ("expression", "after", "expected"),
    [
        ("0 8 * * *", "2024-03-09T13:00:00Z", "2024-03-10T08:00:00-04:00"),
        ("0 8 * * *", "2024-11-02T12:00:00Z", "2024-11-03T08:00:00-05:00"),
        ("30 2 * * *", "2024-03-10T05:00:00Z", "2024-03-10T03:00:00-04:00"),
        ("30 1 * * *", "2024-11-03T04:00:00Z", "2024-11-03T01:30:00-04:00"),
        ("30 1 * * *", "2024-11-03T05:30:00Z", "2024-11-04T01:30:00-05:00"),
        ("30 1 * * *", "2024-11-03T06:15:00Z", "2024-11-04T01:30:00-05:00"),
    ],
)
def test_next_run_at_dst_transition(expression: str, after: str, expected: str):
    start = datetime.fromisoformat(after)
    result = parse_cron(expression).next_run(start, tz=ZoneInfo("America/New_York"))
    assert result.isoformat() == expected
    assert result.fold == 0
    assert result.astimezone(UTC) > start.astimezone(UTC)


def test_next_run_walks_fall_back_hour_once():
    zone = ZoneInfo("America/New_York")
    cron = parse_cron("*/15 * * * *")
    after = datetime(2024, 11, 3, 0, 59, tzinfo=zone)
    for expected in (
        "2024-11-03T01:00:00-04:00",
        "2024-11-03T01:15:00-04:00",
        "2024-11-03T01:30:00-04:00",
        "2024-11-03T01:45:00-04:00",
        "2024-11-03T02:00:00-05:00",
    ):
        result = cron.next_run(after, tz=zone)
        assert result.isoformat() == expected
        assert result.fold == 0
        assert result.astimezone(UTC) > after.astimezone(UTC)
        after = result


def test_next_run_uses_nm_tz(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NM_TZ", "America/New_York")
    result = parse_cron("0 8 * * *").next_run(
        datetime.fromisoformat("2024-03-09T13:00Z")
    )
    assert result.isoformat() == "2024-03-10T08:00:00-04:00"


@pytest.mark.parametrize(
    "expression",
    [
        "@daily",
        "* * * *",
        "* * * * * *",
        "*/0 * * * *",
        "60 * * * *",
        "0 24 * * *",
        "0 0 0 * *",
        "0 0 31 4 *",
        "0 0 * 13 *",
        "0 0 * * 8",
        "0 0 * * 1#2",
    ],
)
def test_invalid_expression(expression: str):
    with pytest.raises(ValueError, match="cron") as error:
        parse_cron(expression)
    assert expression in str(error.value)
