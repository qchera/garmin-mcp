"""The iPhone widget's answer (D11): the day's verdict, the next workout, the stored reports.

`judge` and `next_workout` are the rules, `build_report` turns a `get_daily_brief` result into
the day's report. `Widget` serves `GET /widget` (`answer`) from the stored report, refreshes it
from Garmin in the background (`start_refresh`: one daemon thread at a time, started by `answer`
and by the timer `keep_fresh`) and stores the report of a brief fetched through the connector
(`record_brief`). All store through `_store_brief`. Contract and rules:
docs/journal/feat-ios-widget.md.

Garmin is reached only through the tools (`get_daily_brief`, `list_activities`), so the D7 cache
applies. Logs carry exception classes and error codes, never Garmin's text or health values.
`_now` is the wall clock; tests replace it together with `dates.today`.
"""

import asyncio
import logging
import threading
import time as _time
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import Future
from datetime import date, datetime, time, timedelta
from typing import Any, NamedTuple

import anyio

from garmin_mcp import auth, cache, dates, shaping
from garmin_mcp.reports import REPORT_FIELDS, Record, ReportStore, new_record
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
# How long a request waits for Garmin when nothing is stored for today; the script gives up
# after 15 seconds.
ANSWER_SECONDS = 8
REFRESH_THREAD = "garmin-widget-refresh"
# Server-local hours in which the background task asks Garmin: from 07:00, before 23:00.
DAY_START, DAY_END = time(7), time(23)

LOGIN_REQUIRED = "login_required"
RATE_LIMITED = "rate_limited"
UNAVAILABLE = "unavailable"

Workout = dict[str, str]


class Unavailable(Exception):
    """Garmin did not answer and nothing is stored; `code` is the `error` of the 503 body."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class Outcome(NamedTuple):
    """How a refresh ended: the error code, if Garmin failed, and whether that leaves the stored
    answer `stale` (a new brief without the workout list does not)."""

    failure: str | None
    stale: bool


class BackOff(NamedTuple):
    """No refresh for an hour after a rejected login or a rate limit."""

    code: str
    since: float
    tokens: tuple[int, int] | None  # auth.token_stamp() right after the failure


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


def _timestamp() -> str:
    return datetime.fromtimestamp(_now()).astimezone().isoformat(timespec="seconds")


# Part of the brief -> the report's fields that come from it.
PART_FIELDS = {
    "training_readiness": ("readiness", "recovery_min"),
    "sleep": ("sleep",),
    "hrv": ("hrv",),
}


def _is_failed(part: dict[str, Any]) -> bool:
    return part.get("error") == health.UNAVAILABLE


def build_report(brief: dict[str, Any], kept: dict[str, Any] | None = None) -> dict[str, Any]:
    """The report of a `get_daily_brief` result.

    A part Garmin failed for keeps, as a whole, its values in `kept`, the same day's stored
    report, and then also its `generated_at`: the report is only as new as its oldest part, so
    it is not taken for a fresh one. A missing body battery keeps just its value: the wake-up
    value does not change during the day, and the brief does not say whether it is missing or
    Garmin failed.
    """
    generated_at = _timestamp()
    readiness, sleep, hrv = brief["training_readiness"], brief["sleep"], brief["hrv"]
    values = {
        "readiness": {"score": readiness["score"], "level": readiness["level"]},
        "recovery_min": readiness["recovery_time_min"],
        "sleep": {"total_min": sleep["total_min"], "score": sleep["score"]},
        "hrv": {
            "last_night": hrv["last_night_avg"],
            "low": hrv["baseline_low"],
            "high": hrv["baseline_upper"],
        },
        "body_battery": brief["body_battery_at_wake"],
    }
    if kept is not None:
        for part, fields in PART_FIELDS.items():
            if _is_failed(brief[part]):
                values.update({field: kept[field] for field in fields})
                generated_at = kept["generated_at"]
        if values["body_battery"] is None:
            values["body_battery"] = kept["body_battery"]
    verdict, reasons = judge(
        score=values["readiness"]["score"],
        level=values["readiness"]["level"],
        recovery_min=values["recovery_min"],
        sleep_min=values["sleep"]["total_min"],
        hrv=values["hrv"]["last_night"],
        hrv_low=values["hrv"]["low"],
        body_battery=values["body_battery"],
    )
    return {
        "date": brief["date"],
        "generated_at": generated_at,
        "verdict": verdict,
        "reasons": reasons,
        **values,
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


def _is_empty(report: dict[str, Any]) -> bool:
    return all(value is None for value in (*_main_values(report), report["body_battery"]))


def _age(timestamp: str) -> float:
    return _now() - datetime.fromisoformat(timestamp).timestamp()


def _fresh_seconds(report: dict[str, Any]) -> float:
    """How long a full report is fresh: 3 hours, but 30 minutes without the body battery, as the
    brief does not say whether Garmin failed for it."""
    return RETRY_SECONDS if report["body_battery"] is None else FRESH_SECONDS


def _is_fresh(report: dict[str, Any]) -> bool:
    return is_complete(report) and 0 <= _age(report["generated_at"]) < _fresh_seconds(report)


def _is_recent(timestamp: str | None) -> bool:
    """Young enough for Garmin's answer to be still in the D7 cache."""
    return timestamp is not None and 0 <= _age(timestamp) < cache.RECENT_TTL_SECONDS


def _brief_due(record: Record | None) -> bool:
    report = record and record["report"]
    return not report or not (_is_fresh(report) or _is_recent(report["generated_at"]))


def _list_due(record: Record | None) -> bool:
    return record is None or not _is_recent(record["listed_at"])


def _same_values(old: dict[str, Any], new: dict[str, Any]) -> bool:
    return {**new, "generated_at": old["generated_at"]} == old


def _same_fetch(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Whether `new` repeats `old` out of the D7 cache, i.e. was not fetched from Garmin again."""
    return _is_recent(old["generated_at"]) and _same_values(old, new)


async def _finished(refresh: Future[None], timeout: float | None = None) -> None:
    """Wait for `refresh` without a thread. Neither a timeout nor a cancellation stops it."""
    waiter = asyncio.wrap_future(refresh)
    try:
        await asyncio.wait([waiter], timeout=timeout)
    finally:
        waiter.cancel()  # only detaches: a running Future cannot be cancelled


class Widget:
    """The widget's data for one workout cycle. Thread-safe.

    Requests read the store; Garmin is called only in the refresh thread.
    """

    def __init__(self, cycle: Sequence[str], store: ReportStore) -> None:
        self._cycle = tuple(cycle)
        self._store = store
        # Guards the fields below; never held during a Garmin call.
        self._lock = threading.Lock()
        self._running: Future[None] | None = None
        self._last = Outcome(None, stale=False)
        self._back_off: BackOff | None = None
        self._connector_briefs = 0  # how many times record_brief cleared the two above

    async def answer(self) -> dict[str, Any]:
        """The `GET /widget` payload; Unavailable when there is nothing to show.

        Today's stored report is served at once, and the refresh it may be due for is seen by
        the next request. Only without one, or with one that has no values yet, does the request
        wait, up to ANSWER_SECONDS.
        """
        today = dates.today()
        record = self._store.get(today)
        if _brief_due(record) or _list_due(record):
            try:
                refresh = self.start_refresh()
            except Exception as error:  # noqa: BLE001 - the stored report can still be served
                logger.warning("Widget refresh did not start: %s", type(error).__name__)
                refresh = None
            if refresh is not None and (record is None or _is_empty(record["report"])):
                await _finished(refresh, ANSWER_SECONDS)
                record = self._store.get(today)
        return self._payload(today, record)

    def record_brief(self, brief: dict[str, Any]) -> None:
        """Store the report of a brief the connector fetched, when it is today's. One that came
        from Garmin, not from the D7 cache, also shows that Garmin answers again."""
        today = dates.today()
        if brief["date"] != today.isoformat():
            return
        record = self._store.get(today)
        kept = record and record["report"]
        repeated = kept is not None and _same_fetch(kept, build_report(brief, kept))
        if self._store_brief(brief) and not repeated:
            with self._lock:
                self._last, self._back_off = Outcome(None, stale=False), None
                self._connector_briefs += 1

    # --- refreshing ---

    def start_refresh(self) -> Future[None] | None:
        """The running refresh, or a new one; None during a back-off.

        A daemon thread of its own: a hung Garmin call takes no thread of the pool the MCP tools
        run on, and does not keep the process from exiting.
        """
        with self._lock:
            if self._running is None and not self._back_off_left():
                refresh: Future[None] = Future()
                refresh.set_running_or_notify_cancel()
                threading.Thread(
                    target=self._run,
                    args=(refresh, self._connector_briefs),
                    name=REFRESH_THREAD,
                    daemon=True,
                ).start()
                self._running = refresh
            return self._running

    def _run(self, refresh: Future[None], connector_briefs: int) -> None:
        """The refresh thread. `connector_briefs`: the counter when it started."""
        outcome, back_off = Outcome(UNAVAILABLE, stale=True), None
        try:
            outcome = self.refresh()
            if outcome.failure in (LOGIN_REQUIRED, RATE_LIMITED):
                # The stamp is taken after the failure: on a 401 the library itself saves
                # refreshed tokens before it raises, and that must not end the back-off. The
                # cost: a login the owner made during this refresh is noticed an hour late.
                back_off = BackOff(outcome.failure, _now(), auth.token_stamp())
        except Exception as error:  # noqa: BLE001 - the next refresh must be able to start
            outcome = Outcome(self._failed(error), stale=True)
        finally:
            with self._lock:
                self._running = None
                # A brief the connector got meanwhile is newer than this failure.
                if outcome.failure is None or connector_briefs == self._connector_briefs:
                    self._last, self._back_off = outcome, back_off
            refresh.set_result(None)

    def _back_off_left(self) -> float:
        """Seconds until Garmin may be asked again. New tokens end the wait for a login."""
        held = self._back_off
        if held is None or (held.code == LOGIN_REQUIRED and auth.token_stamp() != held.tokens):
            return 0
        passed = _now() - held.since
        return BACKOFF_SECONDS - passed if 0 <= passed < BACKOFF_SECONDS else 0

    def refresh(self) -> Outcome:
        """Ask Garmin for what is due and store it. Blocks; runs in the refresh thread."""
        today = dates.today()
        record = self._store.get(today)
        brief_due = _brief_due(record)
        if brief_due:
            try:
                if not self._store_brief(health.get_daily_brief(today.isoformat())):
                    logger.warning("Widget refresh: no part of the brief is new")
                    return Outcome(UNAVAILABLE, stale=True)
            except Exception as error:  # noqa: BLE001 - whatever it is, the stored report stays
                return Outcome(self._failed(error), stale=True)
        if _list_due(record):
            try:
                last = self._fetch_last_workout(today)
            except Exception as error:  # noqa: BLE001 - the same for the stored workout
                return Outcome(self._failed(error), stale=not brief_due)
            listed = {"last_workout": last, "listed_at": _timestamp()}
            self._store.update(today, lambda old, _: old and {**old, **listed})
        return Outcome(None, stale=False)

    def _failed(self, error: Exception) -> str:
        code = _error_code(error)
        logger.warning("Widget refresh failed: %s (%s)", code, type(error).__name__)
        return code

    def _store_brief(self, brief: dict[str, Any]) -> bool:
        """Store the brief's report, merged with the day's stored one unless that is better.
        False when Garmin failed for a part and the other parts add nothing to what is stored."""
        degraded = any(_is_failed(brief[part]) for part in PART_FIELDS)
        failed = False

        def merge(old: Record | None, previous: Record | None) -> Record | None:
            nonlocal failed
            if old is None:
                report = build_report(brief)
                failed = degraded and _is_empty(report)
                workout = previous and previous["last_workout"]
                return None if failed else new_record(report, workout)
            kept = old["report"]
            report = build_report(brief, kept)
            downgrade = is_complete(kept) and not is_complete(report)
            failed = degraded and (downgrade or _same_values(kept, report))
            if failed or downgrade or _same_fetch(kept, report):
                return old
            return {**old, "report": report}

        self._store.update(dates.parse(brief["date"]), merge)
        return not failed

    def _fetch_last_workout(self, today: date) -> Workout | None:
        # No activity_type: filtering by type would cost a call for Garmin's type list.
        listed = activities.list_activities(
            (today - timedelta(days=WORKOUT_DAYS)).isoformat(),
            today.isoformat(),
            limit=activities.MAX_LIMIT,
        )
        return last_workout(listed["activities"], self._cycle)

    # --- answering ---

    def _payload(self, today: date, record: Record | None) -> dict[str, Any]:
        """The contract's JSON from today's `record`; without one, stale, with yesterday's report
        as `previous` and its workout."""
        with self._lock:
            last_pass = self._last
        previous = self._store.get(today - timedelta(days=1))
        source = record or previous
        if source is None:
            raise Unavailable(last_pass.failure or UNAVAILABLE)

        last = source["last_workout"]
        following = next_workout(last, self._cycle)
        # Garmin listed the workouts today. Not known for a stored one that has left the cycle.
        listed = record is not None and record["listed_at"] is not None
        if last is not None and following is None:
            last, listed = None, False
        trained_today = False if listed else None
        if last is not None and last["date"] == today.isoformat():
            trained_today = True

        fields = ("date", "verdict", "readiness", "sleep", "hrv", "body_battery")
        return {
            **(record["report"] if record else _empty_report(today.isoformat())),
            "stale": record is None or last_pass.stale,
            "next_workout": following,
            "last_workout": last,
            "trained_today": trained_today,
            "previous": previous and {field: previous["report"][field] for field in fields},
        }

    def next_delay(self) -> float:
        """Seconds until the background task's next refresh: when a full report expires, but 30
        minutes after a failure or without such a report, and not before a back-off ends."""
        record = self._store.get(dates.today())
        with self._lock:
            failure, held = self._last.failure, self._back_off_left()
        delay = RETRY_SECONDS
        if record is not None and _is_fresh(record["report"]):
            report = record["report"]
            left = _fresh_seconds(report) - _age(report["generated_at"])
            delay = min(left, RETRY_SECONDS) if failure else left
        return max(delay, held, 1)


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

    It shares the refresh with `/widget` requests. Cancelling it at shutdown does not wait for a
    Garmin call that is still running.
    """
    night = _wait_for_daytime(0)
    if night:
        await sleep(night)
    while True:
        try:
            refresh = widget.start_refresh()
            if refresh is not None:
                await _finished(refresh)
            delay = widget.next_delay()
        except Exception as error:  # noqa: BLE001 - the loop must outlive any bug in one pass
            logger.warning("Background report failed: %s", type(error).__name__)
            delay = RETRY_SECONDS
        await sleep(_wait_for_daytime(delay))
