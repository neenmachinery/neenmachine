"""Numeric five-field cron evaluated in UTC."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from croniter import croniter

_ITEM = r"(?:\*|[0-9]+(?:-[0-9]+)?)(?:/[1-9][0-9]*)?"
_FIELD = re.compile(rf"{_ITEM}(?:,{_ITEM})*")


@dataclass(frozen=True, slots=True)
class Cron:
    """A validated cron expression. Construct with :func:`parse_cron`."""

    expression: str

    def next_run(self, after: datetime) -> datetime:
        """Return the first matching UTC minute strictly after an aware datetime.

        Raises ValueError for a naive datetime or if no matching date is found.
        """
        if after.utcoffset() is None:
            raise ValueError("after must be a timezone-aware datetime")
        return croniter(self.expression, after.astimezone(UTC)).get_next(datetime)


def parse_cron(expression: str) -> Cron:
    """Validate minute, hour, day-of-month, month, day-of-week, or raise ValueError.

    Fields accept numbers, '*', lists, ranges, and steps. Sunday is 0 or 7.
    If day-of-month and day-of-week are both restricted, either can match.
    """
    fields = expression.split()
    normalized = " ".join(fields)
    if (
        len(fields) != 5
        or not all(_FIELD.fullmatch(field) for field in fields)
        or not croniter.is_valid(normalized)
    ):
        raise ValueError("invalid five-field cron expression")
    return Cron(normalized)
