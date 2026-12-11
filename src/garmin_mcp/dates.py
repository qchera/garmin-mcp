"""Calendar dates shared by the tools and the response cache.

`today()` is the single patch point for "today" in tests: call it as `dates.today()`.
"""

from datetime import date, datetime


def today() -> date:
    """Today's local date."""
    return date.today()


def parse(value: str) -> date:
    """A strict YYYY-MM-DD date; ValueError for anything else (other formats, non-strings)."""
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError(f"not a YYYY-MM-DD date: {value!r}")
    return datetime.strptime(value, "%Y-%m-%d").date()
