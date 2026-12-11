"""Health and wellness tools (read-only).

- get_daily_summary: per-day steps, calories, heart rate, stress, body battery, intensity.
- get_sleep: per-night sleep stages, score, overnight HRV, resting HR.
- get_hrv: per-night heart rate variability summary.
- get_body_composition: weight and body composition measurements over a date range.

get_daily_summary and get_sleep make one Garmin call per day, get_hrv one call per range (D7);
all three share one loop (`_per_day`) and cap the range at 31 days (Garmin rate-limits). Every
day in the range gets an entry, so `count` is the number of days and gaps stay visible. A day Garmin cannot answer keeps all fields null plus an `error` marker:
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

from garmin_mcp import auth, dates, shaping, tools
from garmin_mcp.tools import date_range, each_day

logger = logging.getLogger(__name__)

MAX_DAILY_RANGE_DAYS = 31

NO_DATA = "no_data"
UNAVAILABLE = "unavailable"

# A health shaper: (raw, day, *, keep_empty=False) -> entry, or None for a day without data.
Shape = Callable[..., dict[str, Any] | None]
# A fetch step: (first, last) day of one Garmin call, both YYYY-MM-DD and on or before today
# -> {day: raw answer}. Raises the `auth` errors.
Fetch = Callable[[str, str], dict[str, Any]]


def _null_entry(shape: Shape, day: str, error: str) -> dict[str, Any]:
    """All fields null plus the `error` marker."""
    return {**shape(None, day, keep_empty=True), "error": error}


def _per_day(
    key: str,
    shape: Shape,
    fetch: Fetch,
    start_date: str,
    end_date: str | None,
    *,
    whole_range: bool = False,
) -> dict[str, Any]:
    """`{"count": n, key: entries}`: one shaped entry per day of the range (end defaults to
    start), with the D6 rules for days Garmin cannot answer.

    `fetch` runs once per day, or once for the days up to min(end, today) with `whole_range`.
    Days after today are not asked for (`no_data`); a day missing from the answer, or one the
    shaper finds empty, is `no_data`; GarminNotFound marks the fetched days `no_data` and
    GarminUnavailable `unavailable`. Every other error (GarminRateLimited, GarminAuthRequired,
    GarminLoginFailed, GarminProfileUnavailable) propagates and aborts the whole range.
    """
    start, end = date_range(start_date, end_date, MAX_DAILY_RANGE_DAYS)
    today = dates.today()
    asked = each_day(start, min(end, today)) if start <= today else []
    batches = [asked] if whole_range and asked else [[day] for day in asked]

    raws: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for batch in batches:
        first, last = batch[0], batch[-1]
        try:
            raws.update(fetch(first, last))
        except auth.GarminNotFound:
            pass
        except auth.GarminUnavailable:
            logger.warning("Garmin failed for %s %s..%s", key, first, last)
            errors.update(dict.fromkeys(batch, UNAVAILABLE))

    entries = []
    for day in each_day(start, end):
        entry = shape(raws[day], day) if day in raws and day in asked else None
        if entry is None:
            entry = _null_entry(shape, day, errors.get(day, NO_DATA))
        entries.append(entry)
    return {"count": len(entries), key: entries}


def _each_day(method: str) -> Fetch:
    """A fetch step asking `method(day)` for a single day."""

    def fetch(first: str, last: str) -> dict[str, Any]:
        return {first: auth.call(method, first)}

    return fetch


def _hrv_range(first: str, last: str) -> dict[str, Any]:
    """`get_hrv_data_range` items by calendarDate, each wrapped like `get_hrv_data(day)`."""
    raw = auth.call("get_hrv_data_range", first, last)
    items = raw.get("hrvSummaries") if isinstance(raw, dict) else None
    return {
        item["calendarDate"]: {"hrvSummary": item}
        for item in items or []
        if isinstance(item, dict) and isinstance(item.get("calendarDate"), str)
    }


def get_daily_summary(start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """Daily summaries from `get_user_summary`, one Garmin call per day."""
    fetch = _each_day("get_user_summary")
    return _per_day("days", shaping.daily_summary, fetch, start_date, end_date)


def get_sleep(start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """Nights from `get_sleep_data`, one Garmin call per night (dated by the wake-up day)."""
    fetch = _each_day("get_sleep_data")
    return _per_day("nights", shaping.sleep_night, fetch, start_date, end_date)


def get_hrv(start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """HRV nights from one `get_hrv_data_range` call up to min(end, today), none for a range
    wholly in the future (D7). A failure marks every asked day, as in `_per_day`."""
    return _per_day("nights", shaping.hrv_night, _hrv_range, start_date, end_date, whole_range=True)


def get_body_composition(start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """Body composition measurements in one Garmin call; end_date defaults to today."""
    start, end = date_range(
        start_date, end_date, tools.MAX_YEAR_RANGE_DAYS, default_end=dates.today()
    )
    raw = auth.call("get_body_composition", start.isoformat(), end.isoformat())
    measurements = shaping.body_composition(raw)
    return {"count": len(measurements), "measurements": measurements}
