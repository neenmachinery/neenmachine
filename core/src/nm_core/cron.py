"""Numeric five-field cron evaluated in local wall-clock time."""

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, CroniterError, croniter

_ITEM = r"(?:\*|[0-9]+(?:-[0-9]+)?)(?:/[1-9][0-9]*)?"
_FIELD = re.compile(rf"{_ITEM}(?:,{_ITEM})*")


def schedule_zone() -> ZoneInfo:
    """The zone for schedules and displayed times: NM_TZ, else the host zone."""
    if (name := os.environ.get("NM_TZ")) is not None:
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError(
                f"NM_TZ must name an IANA time zone, got {name!r}"
            ) from None
    with Path("/etc/localtime").open("rb") as file:
        return ZoneInfo.from_file(file)


@dataclass(frozen=True, slots=True)
class Cron:
    """A validated cron expression. Construct with :func:`parse_cron`."""

    expression: str

    def next_run(self, after: datetime, *, tz: ZoneInfo | None = None) -> datetime:
        """Return an aware run time strictly after an aware datetime.

        Use the supplied zone, NM_TZ, or the host zone, in that order. At DST
        transitions, skipped times move to the first valid minute. Repeated
        wall-clock minutes run only on their first occurrence (fold=0).
        """
        if after.utcoffset() is None:
            raise ValueError("after must be a timezone-aware datetime")
        zone = tz if tz is not None else schedule_zone()
        runs = croniter(self.expression, after.astimezone(zone))
        while (run := runs.get_next(datetime)).fold:
            continue
        return run


def parse_cron(expression: str) -> Cron:
    """Validate minute, hour, day-of-month, month, day-of-week, or raise ValueError.

    Fields accept numbers, '*', lists, ranges, and steps. Sunday is 0 or 7.
    If day-of-month and day-of-week are both restricted, either can match.
    """
    fields = expression.split()
    normalized = " ".join(fields)
    if len(fields) != 5 or not all(_FIELD.fullmatch(field) for field in fields):
        raise ValueError(f"invalid five-field cron expression {expression!r}")
    try:
        # Check for a calendar match independently of the host clock and zone.
        croniter(normalized, datetime(2000, 1, 1, tzinfo=UTC)).get_next(datetime)
    except CroniterBadDateError:
        raise ValueError(
            f"cron expression {expression!r} has no possible run date"
        ) from None
    except CroniterError:
        raise ValueError(f"invalid five-field cron expression {expression!r}") from None
    return Cron(normalized)
