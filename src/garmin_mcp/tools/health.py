"""Health and wellness tools (read-only).

- get_daily_summary: per-day steps, calories, heart rate, stress, body battery, intensity.
- get_sleep: per-night sleep stages, score, overnight HRV, resting HR.
- get_hrv: per-night heart rate variability summary.
- get_body_composition: weight and body composition measurements over a date range.

The three per-day tools make one Garmin call per day, so their range is capped at 31 days
(Garmin rate-limits). Every day in the range gets an entry, so `count` is the number of days and
gaps stay visible. A day Garmin cannot answer keeps all fields null plus an `error` marker:
`no_data` (`auth.GarminNotFound`: a 404, the library's "No data received from server" or a
privacy-protected day; an answer with nothing in it; or a day after today, which is not asked
for at all) or `unavailable` (`auth.GarminUnavailable`: any other connection error, e.g. a 5xx
after the library's retries). Successful days have no `error` key. A rate limit, a login
problem (`GarminAuthRequired`, `GarminLoginFailed`) or a profile failure
(`GarminProfileUnavailable`) still aborts the whole call: the next days would fail the same way.
"""

import logging
from collections.abc import Callable
from typing import Any

from garmin_mcp import auth, shaping, tools
from garmin_mcp.tools import date_range, each_day

logger = logging.getLogger(__name__)

MAX_DAILY_RANGE_DAYS = 31

NO_DATA = "no_data"
UNAVAILABLE = "unavailable"

# A health shaper: (raw, day, *, keep_empty=False) -> entry, or None for a day without data.
Shape = Callable[..., dict[str, Any] | None]


def _one_day(method: str, day: str, shape: Shape, today: str) -> dict[str, Any]:
    """The shaped entry for one day; a day Garmin cannot answer gets nulls and an `error`.

    A day after `today` has no data yet and is not asked for. GarminRateLimited,
    GarminAuthRequired, GarminLoginFailed and GarminProfileUnavailable propagate and abort the
    whole range.
    """
    error = NO_DATA
    if day <= today:
        try:
            entry = shape(auth.call(method, day), day)
        except auth.GarminNotFound:
            entry = None
        except auth.GarminUnavailable:
            logger.warning("Garmin %s failed for %s", method, day)
            entry, error = None, UNAVAILABLE
        if entry is not None:
            return entry
    return {**shape(None, day, keep_empty=True), "error": error}


def _per_day(
    method: str, key: str, shape: Shape, start_date: str, end_date: str | None
) -> dict[str, Any]:
    """`{"count": n, key: entries}`: one `auth.call(method, day)` per day of the range (end
    defaults to start), shaped."""
    start, end = date_range(start_date, end_date, MAX_DAILY_RANGE_DAYS)
    today = tools.today().isoformat()
    entries = [_one_day(method, day, shape, today) for day in each_day(start, end)]
    return {"count": len(entries), key: entries}


def get_daily_summary(start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """Daily summaries from `get_user_summary`, one Garmin call per day."""
    return _per_day("get_user_summary", "days", shaping.daily_summary, start_date, end_date)


def get_sleep(start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """Nights from `get_sleep_data`, one Garmin call per night (dated by the wake-up day)."""
    return _per_day("get_sleep_data", "nights", shaping.sleep_night, start_date, end_date)


def get_hrv(start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """HRV nights from `get_hrv_data` (None for a night without data gives a `no_data` entry)."""
    return _per_day("get_hrv_data", "nights", shaping.hrv_night, start_date, end_date)


def get_body_composition(start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """Body composition measurements in one Garmin call; end_date defaults to today."""
    start, end = date_range(
        start_date, end_date, tools.MAX_YEAR_RANGE_DAYS, default_end=tools.today()
    )
    raw = auth.call("get_body_composition", start.isoformat(), end.isoformat())
    measurements = shaping.body_composition(raw)
    return {"count": len(measurements), "measurements": measurements}
