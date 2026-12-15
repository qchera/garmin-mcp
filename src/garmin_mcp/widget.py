"""The iPhone widget's answer (D11): the day's verdict, the next workout, the stored reports.

`judge` and `next_workout` are the rules, `build_report` turns a `get_daily_brief` result into
the day's report. `Widget` serves `GET /widget` (`answer`), stores the report of a brief fetched
through the connector (`record_brief`) and refreshes it in the background (`keep_fresh`). All
three store through `_store_brief`. Contract and rules: docs/journal/feat-ios-widget.md.

Garmin is reached only through the tools (`get_daily_brief`, `list_activities`), so the D7 cache
applies. Logs carry exception classes and error codes, never Garmin's text or health values.
`_now` is the wall clock; tests replace it together with `dates.today`.
"""

import logging
import threading
import time as _time
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time, timedelta
from typing import Any, NamedTuple

import anyio
import anyio.to_thread

from garmin_mcp import auth, cache, dates, shaping
from garmin_mcp.reports import REPORT_FIELDS, Record, ReportStore
from garmin_mcp.tools import activities, health

logger = logging.getLogger(__name__)

_now: Callable[[], float] = _time.time

MIN_READINESS = 70
MIN_BODY_BATTERY = 60
MIN_SLEEP_MIN = 6 * 60
MAX_RECOVERY_MIN = 24 * 60
LOW_LEVELS = ("LOW", "POOR")

WORKOUT_DAYS = 30
FRESH_SECONDS = 3 * 60 * 60
RETRY_SECONDS = 30 * 60
BACKOFF_SECONDS = 60 * 60
# Server-local hours in which the background task asks Garmin: from 07:00, before 23:00.
DAY_START, DAY_END = time(7), time(23)

LOGIN_REQUIRED = "login_required"
RATE_LIMITED = "rate_limited"
UNAVAILABLE = "unavailable"

GARMIN_ERRORS = (
    auth.GarminAuthRequired,
    auth.GarminRateLimited,
    auth.GarminLoginFailed,
    auth.GarminProfileUnavailable,
    auth.GarminUnavailable,
    auth.GarminNotFound,
)

Workout = dict[str, str]


class Unavailable(Exception):
    """Garmin did not answer and nothing is stored; `code` is the `error` of the 503 body."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class Outcome(NamedTuple):
    """One pass: the payload (None when there is nothing to show) and Garmin's failure, if any."""

    payload: dict[str, Any] | None
    failure: str | None


def _error_code(error: Exception) -> str:
    if isinstance(error, auth.GarminAuthRequired):
        return LOGIN_REQUIRED
    if isinstance(error, auth.GarminRateLimited):
        return RATE_LIMITED
    return UNAVAILABLE


# --- rules ---------------------------------------------------------------------------------


def judge(
    *,
    score: float | None,
    level: str | None,
    recovery_min: float | None,
    sleep_min: float | None,
    hrv: float | None,
    hrv_low: float | None,
    body_battery: float | None,
) -> tuple[str | None, list[str]]:
    """(verdict, reason codes why it is not `hard`). An unknown value confirms no condition."""
    if score is None:
        return None, []

    hrv_known = hrv is not None and hrv_low is not None
    failed = {
        "readiness": score < MIN_READINESS or level in LOW_LEVELS,
        "hrv": not hrv_known or hrv < hrv_low,
        "body_battery": body_battery is None or body_battery < MIN_BODY_BATTERY,
        "sleep": sleep_min is None or sleep_min < MIN_SLEEP_MIN,
        "recovery": recovery_min is not None and recovery_min > MAX_RECOVERY_MIN,
    }
    reasons = [code for code, is_failed in failed.items() if is_failed]

    all_known = hrv_known and body_battery is not None and sleep_min is not None
    run_down = all_known and failed["hrv"] and failed["body_battery"] and failed["sleep"]
    if level in LOW_LEVELS or failed["recovery"] or run_down:
        return "easy", reasons
    return ("moderate" if reasons else "hard"), reasons


def workout_key(name: str | None) -> str:
    """How workout names are compared: ignoring case and surrounding spaces."""
    return (name or "").strip().casefold()


def _in_cycle(name: str | None, cycle: Sequence[str]) -> int | None:
    """The position of `name` in the cycle, or None."""
    keys = [workout_key(item) for item in cycle]
    return keys.index(workout_key(name)) if workout_key(name) in keys else None


def last_workout(items: list[dict[str, Any]], cycle: Sequence[str]) -> Workout | None:
    """The newest strength activity (a `list_activities` item) named in the cycle."""
    matching = [
        item
        for item in items
        if shaping.is_strength(item)
        and item.get("start")
        and _in_cycle(item.get("name"), cycle) is not None
    ]
    if not matching:
        return None
    newest = max(matching, key=lambda item: item["start"])
    return {"name": cycle[_in_cycle(newest["name"], cycle)], "date": newest["start"][:10]}


def next_workout(last: Workout | None, cycle: Sequence[str]) -> str | None:
    """The cycle's workout after `last`, wrapping around."""
    position = None if last is None else _in_cycle(last["name"], cycle)
    return None if position is None else cycle[(position + 1) % len(cycle)]


# --- the day's report ----------------------------------------------------------------------


def _empty_report(day: str) -> dict[str, Any]:
    """The report of a day nothing is known about."""
    nulls = {field: dict.fromkeys(keys) if keys else None for field, keys in REPORT_FIELDS.items()}
    return {**nulls, "date": day, "reasons": []}


def build_report(brief: dict[str, Any], known_body_battery: float | None = None) -> dict[str, Any]:
    """The report of a `get_daily_brief` result.

    `known_body_battery` is used when the brief has none: the wake-up value does not change
    during the day, and the brief does not say whether it is missing or Garmin failed.
    """
    readiness, sleep, hrv = brief["training_readiness"], brief["sleep"], brief["hrv"]
    body_battery = brief["body_battery_at_wake"]
    if body_battery is None:
        body_battery = known_body_battery
    verdict, reasons = judge(
        score=readiness["score"],
        level=readiness["level"],
        recovery_min=readiness["recovery_time_min"],
        sleep_min=sleep["total_min"],
        hrv=hrv["last_night_avg"],
        hrv_low=hrv["baseline_low"],
        body_battery=body_battery,
    )
    return {
        "date": brief["date"],
        "generated_at": datetime.fromtimestamp(_now()).astimezone().isoformat(timespec="seconds"),
        "verdict": verdict,
        "reasons": reasons,
        "readiness": {"score": readiness["score"], "level": readiness["level"]},
        "recovery_min": readiness["recovery_time_min"],
        "sleep": {"total_min": sleep["total_min"], "score": sleep["score"]},
        "hrv": {
            "last_night": hrv["last_night_avg"],
            "low": hrv["baseline_low"],
            "high": hrv["baseline_upper"],
        },
        "body_battery": body_battery,
    }


def _main_values(report: dict[str, Any]) -> tuple[Any, ...]:
    return (
        report["readiness"]["score"],
        report["sleep"]["total_min"],
        report["hrv"]["last_night"],
    )


def is_complete(report: dict[str, Any]) -> bool:
    """Readiness score, sleep and HRV are all there."""
    return None not in _main_values(report)


def _known(report: dict[str, Any]) -> int:
    values = (*_main_values(report), report["body_battery"])
    return sum(value is not None for value in values)


def _age(report: dict[str, Any]) -> float:
    return _now() - datetime.fromisoformat(report["generated_at"]).timestamp()


def _refresh_seconds(report: dict[str, Any] | None) -> float:
    """How old the day's report may get before Garmin is asked again: 3 hours for a full one, but
    30 minutes without the body battery, as the brief does not say whether Garmin failed for it."""
    if report is None or not is_complete(report) or report["body_battery"] is None:
        return RETRY_SECONDS
    return FRESH_SECONDS


def _is_fresh(report: dict[str, Any]) -> bool:
    return is_complete(report) and 0 <= _age(report) < _refresh_seconds(report)


def _same_fetch(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Whether `new` repeats `old` out of the D7 cache, i.e. was not fetched from Garmin again."""
    return (
        0 <= _age(old) < cache.RECENT_TTL_SECONDS
        and {**new, "generated_at": old["generated_at"]} == old
    )


class Widget:
    """The widget's data for one workout cycle. Thread-safe; its methods block on Garmin."""

    def __init__(self, cycle: Sequence[str], store: ReportStore) -> None:
        self._cycle = tuple(cycle)
        self._store = store
        # One Garmin pass at a time: a concurrent request waits and reuses the stored report.
        self._fetch_lock = threading.Lock()

    def answer(self) -> dict[str, Any]:
        """The `GET /widget` payload; Unavailable when there is nothing to show."""
        outcome = self.refresh()
        if outcome.payload is None:
            raise Unavailable(outcome.failure or UNAVAILABLE)
        return outcome.payload

    def record_brief(self, brief: dict[str, Any]) -> None:
        """Store the report of a brief the connector fetched, when it is today's."""
        if brief["date"] == dates.today().isoformat():
            self._store_brief(brief)

    def refresh(self) -> Outcome:
        """Today's payload, asking Garmin for the brief unless a fresh full report is stored."""
        with self._fetch_lock:
            today = dates.today()
            record = self._store.get(today)
            stored = record is not None and _is_fresh(record["report"])
            if stored:
                report = record["report"]
            else:
                try:
                    report = self._store_brief(health.get_daily_brief(today.isoformat()))
                except GARMIN_ERRORS as error:
                    return self._fallback(today, _error_code(error))
                if report is None:
                    return self._fallback(today, UNAVAILABLE)

            try:
                last = self._fetch_last_workout(today)
            except GARMIN_ERRORS as error:
                code = _error_code(error)
                if stored and record["last_workout"] is not None:
                    return self._fallback(today, code)
                logger.warning("Widget without workouts: %s", code)
                return Outcome(self._payload(today, report, None, stale=False), code)
            self._store.update(today, lambda old, _: old and {**old, "last_workout": last})
            return Outcome(self._payload(today, report, last, stale=False, listed=True), None)

    def _store_brief(self, brief: dict[str, Any]) -> dict[str, Any] | None:
        """Store the brief's report unless the day's stored one is better; returns the better
        one. None when Garmin failed for a part and the brief adds nothing to what is stored."""
        degraded = any(
            brief[part].get("error") == health.UNAVAILABLE
            for part in ("training_readiness", "sleep", "hrv")
        )
        report = build_report(brief)
        failed = False

        def merge(old: Record | None, previous: Record | None) -> Record | None:
            nonlocal report, failed
            if old is None:
                failed = degraded and not _known(report)
                if not _known(report):
                    return None
                return {"report": report, "last_workout": previous and previous["last_workout"]}
            kept = old["report"]
            report = build_report(brief, kept["body_battery"])
            failed = degraded and _known(report) <= _known(kept)
            downgrade = is_complete(kept) and not is_complete(report)
            if failed or downgrade or _same_fetch(kept, report):
                report = kept
            return {**old, "report": report}

        self._store.update(dates.parse(brief["date"]), merge)
        return None if failed else report

    def _fetch_last_workout(self, today: date) -> Workout | None:
        # No activity_type: filtering by type would cost a call for Garmin's type list.
        listed = activities.list_activities(
            (today - timedelta(days=WORKOUT_DAYS)).isoformat(),
            today.isoformat(),
            limit=activities.MAX_LIMIT,
        )
        return last_workout(listed["activities"], self._cycle)

    def _fallback(self, today: date, code: str) -> Outcome:
        """The stored answer, marked stale: today's report, or only yesterday's as `previous`."""
        record = self._store.get(today)
        source = record or self._store.get(today - timedelta(days=1))
        logger.warning("Widget: Garmin did not answer (%s), stored: %s", code, source is not None)
        if source is None:
            return Outcome(None, code)
        report = record["report"] if record else _empty_report(today.isoformat())
        return Outcome(self._payload(today, report, source["last_workout"], stale=True), code)

    def _payload(
        self,
        today: date,
        report: dict[str, Any],
        last: Workout | None,
        *,
        stale: bool,
        listed: bool = False,
    ) -> dict[str, Any]:
        """The contract's JSON. `listed`: Garmin answered with the workouts, so no `last` means
        there was none; otherwise it is unknown and `trained_today` is null."""
        following = next_workout(last, self._cycle)
        if following is None:  # e.g. a stored workout that has left the cycle
            last = None
        trained_today = False if listed else None
        if last is not None:
            trained_today = last["date"] == today.isoformat()
        previous = self._store.get(today - timedelta(days=1))
        fields = ("date", "verdict", "readiness", "sleep", "hrv", "body_battery")
        return {
            **report,
            "stale": stale,
            "next_workout": following,
            "last_workout": last,
            "trained_today": trained_today,
            "previous": previous and {field: previous["report"][field] for field in fields},
        }

    def next_delay(self, failure: str | None) -> float:
        """Seconds until the background task's next pass after one that ended in `failure`."""
        record = self._store.get(dates.today())
        report = record and record["report"]
        delay = _refresh_seconds(report)
        if report is not None and _is_fresh(report):
            delay -= _age(report)
        if failure in (LOGIN_REQUIRED, RATE_LIMITED):
            delay = max(delay, BACKOFF_SECONDS)
        return max(delay, 1)


# --- background task -----------------------------------------------------------------------


def _wait_for_daytime(delay: float) -> float:
    """`delay`, extended to the next 07:00 when it would end at night (server's local time)."""
    now = _now()
    wake = datetime.fromtimestamp(now + delay)
    if DAY_START <= wake.time() < DAY_END:
        return delay
    morning = wake.date() if wake.time() < DAY_START else wake.date() + timedelta(days=1)
    return datetime.combine(morning, DAY_START).timestamp() - now


async def keep_fresh(
    widget: Widget, sleep: Callable[[float], Awaitable[None]] = anyio.sleep
) -> None:
    """Refresh the stored report forever, in the daytime; runs inside the app's lifespan.

    Cancelling it at shutdown does not wait for a Garmin call that is still running.
    """
    night = _wait_for_daytime(0)
    if night:
        await sleep(night)
    while True:
        try:
            outcome = await anyio.to_thread.run_sync(widget.refresh, abandon_on_cancel=True)
            delay = widget.next_delay(outcome.failure)
        except Exception as error:  # noqa: BLE001 - the loop must outlive any bug in one pass
            logger.warning("Background report failed: %s", type(error).__name__)
            delay = RETRY_SECONDS
        await sleep(_wait_for_daytime(delay))
