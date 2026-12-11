"""Read-only MCP tools for Garmin Connect, grouped by domain.

Tool functions are plain Python, independent of the MCP SDK; `server.py` registers them.
"""

from datetime import date, datetime, timedelta

# Longest range of the tools that cover it with one Garmin call (body composition, exercise
# history): a year, leap day included.
MAX_YEAR_RANGE_DAYS = 366


class InvalidArgument(ValueError):
    """A tool argument the model can correct; its message is shown to the model."""


def today() -> date:
    """Today's local date; tests patch it (call it as `tools.today()` so the patch applies)."""
    return date.today()


def parse_date(value: str, name: str) -> date:
    """A strict YYYY-MM-DD date; InvalidArgument naming the argument otherwise."""
    try:
        if len(value) != 10:
            raise ValueError
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise InvalidArgument(
            f"{name} must be a valid date in YYYY-MM-DD format, got {value!r}."
        ) from None


def date_range(
    start_date: str, end_date: str | None, max_days: int, default_end: date | None = None
) -> tuple[date, date]:
    """Parse and check an inclusive date range of at most `max_days` days.

    A missing end_date becomes `default_end`, or start_date when that is None too.
    """
    start = parse_date(start_date, "start_date")
    if end_date is not None:
        end = parse_date(end_date, "end_date")
    else:
        end = start if default_end is None else default_end
    if end < start:
        raise InvalidArgument("end_date must be on or after start_date.")
    days = (end - start).days + 1
    if days > max_days:
        raise InvalidArgument(
            f"The date range is {days} days; at most {max_days} days per call. "
            "Split it into shorter ranges."
        )
    return start, end


def each_day(start: date, end: date) -> list[str]:
    """Every date from start to end (inclusive) as YYYY-MM-DD."""
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
