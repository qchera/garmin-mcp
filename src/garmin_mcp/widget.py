"""The iPhone widget's answer (D11): the day's verdict, the next workout, the stored reports.

`judge` and `next_workout` are the rules, `build_report` turns a `get_daily_brief` result into
the day's report. `Widget` serves `GET /widget` (`answer`) from the stored report, gets it from
Garmin in the background (`start_refresh`: one daemon thread at a time, started by `answer` and by
the timer `keep_fresh`) when `schedule.Schedule` says something is due, and stores the report of a
brief fetched through the connector (`record_brief`). Both store through `_store_brief`. Contract
and rules: docs/journal/feat-ios-widget.md.

Garmin is reached only through `health.get_sleep`, `health.brief_and_failures` (the brief tool's
body) and `activities.list_activities`, so the D7 cache applies. Logs carry exception classes and
error codes, never Garmin's text or health values.
`_now` is the wall clock; tests replace it together with `dates.today`.
"""

import asyncio
import logging
import threading
import time as _time
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import Future
from datetime import date, datetime, timedelta
from typing import Any

import anyio

from garmin_mcp import auth, cache, dates, shaping
from garmin_mcp.reports import REPORT_FIELDS, Record, ReportStore, empty_values, new_record
from garmin_mcp.schedule import (
    BRIEF_CALLS,
    FAILURE_PAUSES,
    HOUR,
    LIST_CALLS,
    LOGIN_REQUIRED,
    PROBE_CALLS,
    RATE_LIMITED,
    UNAVAILABLE,
    Schedule,
    is_complete,
    is_day,
    needs_probe,
    until_daytime,
)
from garmin_mcp.tools import activities, health

logger = logging.getLogger(__name__)

_now: Callable[[], float] = _time.time

MIN_READINESS = 70
MIN_BODY_BATTERY = 60
MIN_SLEEP_MIN = 6 * 60
MAX_RECOVERY_MIN = 24 * 60
LOW_LEVELS = ("LOW", "POOR")

WORKOUT_DAYS = 30
# How long after the workout list its "no workout today" is still claimed.
LIST_CURRENT_SECONDS = HOUR
# How long a request waits for Garmin when nothing is stored for today; the script gives up
# after 15 seconds.
ANSWER_SECONDS = 8
REFRESH_THREAD = "garmin-widget-refresh"

Workout = dict[str, str]


class Unavailable(Exception):
    """Garmin did not answer and nothing is stored; `code` is the `error` of the 503 body."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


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
    return {**empty_values(), "date": day, "reasons": []}


def _timestamp() -> str:
    return datetime.fromtimestamp(_now()).astimezone().isoformat(timespec="seconds")


# Part of the brief -> the report's fields that come from it.
PART_FIELDS = {
    "training_readiness": ("readiness", "recovery_min"),
    "sleep": ("sleep", "resting_hr"),
    "hrv": ("hrv",),
    "body_battery_at_wake": ("body_battery",),
}


def build_report(
    brief: dict[str, Any], failed: set[str], kept: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The report of a `get_daily_brief` result.

    A part in `failed` keeps, as a whole, its values in `kept`, the same day's stored report, and
    then also its `generated_at`: the report is only as new as its oldest part. Yesterday's
    summary is not about the day, so it keeps just its values. A missing body battery also keeps
    just its value: the wake-up value does not change during the day, and the connector's brief
    does not say whether it is missing or Garmin failed.
    """
    generated_at = _timestamp()
    readiness, sleep, hrv = brief["training_readiness"], brief["sleep"], brief["hrv"]
    values = {
        "readiness": {"score": readiness["score"], "level": readiness["level"]},
        "recovery_min": readiness["recovery_time_min"],
        "sleep": {key: sleep[key] for key in REPORT_FIELDS["sleep"]},
        "resting_hr": sleep["resting_hr"],
        "hrv": {
            "last_night": hrv["last_night_avg"],
            "low": hrv["baseline_low"],
            "high": hrv["baseline_upper"],
        },
        "body_battery": brief["body_battery_at_wake"],
        "yesterday": {key: brief["yesterday"][key] for key in REPORT_FIELDS["yesterday"]},
    }
    if kept is not None:
        for part, fields in PART_FIELDS.items():
            if part in failed:
                values.update({field: kept[field] for field in fields})
                generated_at = kept["generated_at"]
        if "yesterday" in failed:
            values["yesterday"] = kept["yesterday"]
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


def _is_empty(report: dict[str, Any]) -> bool:
    return (
        report["readiness"]["score"] is None
        and report["sleep"]["total_min"] is None
        and report["hrv"]["last_night"] is None
        and report["body_battery"] is None
    )


def _age(timestamp: str) -> float:
    return _now() - datetime.fromisoformat(timestamp).timestamp()


def _is_recent(timestamp: str | None) -> bool:
    """Young enough for Garmin's answer to be still in the D7 cache."""
    return timestamp is not None and 0 <= _age(timestamp) < cache.RECENT_TTL_SECONDS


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
        self._schedule = Schedule()
        self._connector_briefs = 0  # how many times record_brief ended the pauses

    async def answer(self) -> dict[str, Any]:
        """The `GET /widget` payload; Unavailable when there is nothing to show.

        Today's stored report is served at once, and the refresh it may be due for is seen by
        the next request. Only without one, or with one that has no values yet, does the request
        wait for a refresh, if one runs, up to ANSWER_SECONDS.
        """
        today = dates.today()
        record = self._store.get(today)
        nothing = record is None and self._store.get(today - timedelta(days=1)) is None
        try:
            refresh = self.start_refresh(at_night=nothing)
        except Exception as error:  # noqa: BLE001 - the stored report can still be served
            logger.warning("Widget refresh did not start: %s", type(error).__name__)
            refresh = None
        if refresh is not None and (record is None or _is_empty(record["report"])):
            await _finished(refresh, ANSWER_SECONDS)
            record = self._store.get(today)
        return self._payload(today, record)

    def record_brief(self, brief: dict[str, Any]) -> None:
        """Store the report of a brief the connector fetched, when it is today's. One that came
        from Garmin, not from the D7 cache, also shows that Garmin answers again.

        The brief does not say whether Garmin failed for today's summary. So without a body
        battery it is not taken for a clean one: the widget then asks itself."""
        today = dates.today()
        if brief["date"] != today.isoformat():
            return
        record = self._store.get(today)
        kept = record and record["report"]
        failed = health.failed_parts(brief)
        clean = not failed and brief["body_battery_at_wake"] is not None
        repeated = kept is not None and _same_fetch(kept, build_report(brief, failed, kept))
        if self._store_brief(brief, failed) and not repeated:
            with self._lock:
                self._store.update(
                    today,
                    lambda old, _: (
                        old and self._schedule.connector_answered(_now(), old, clean=clean)
                    ),
                )
                self._connector_briefs += 1

    # --- refreshing ---

    def start_refresh(self, *, at_night: bool = False) -> Future[None] | None:
        """The running refresh, or a new one if something is due. At night none starts, except
        for a request that has nothing at all to show (`at_night`).

        A daemon thread of its own: a hung Garmin call takes no thread of the pool the MCP tools
        run on, and does not keep the process from exiting.
        """
        with self._lock:
            now = _now()
            if (
                self._running is None
                and (at_night or is_day(now))
                and self._schedule.is_due(now, self._store.get(dates.today()))
            ):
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
        try:
            self.refresh(connector_briefs)
        except Exception as error:  # noqa: BLE001 - the next refresh must be able to start
            self._failed(error)
            with self._lock:
                # Which part it was is not known; without a pause the timer would spin.
                self._schedule.failed_brief(_now(), UNAVAILABLE)
                self._schedule.failed_list(_now(), UNAVAILABLE)
        finally:
            with self._lock:
                self._running = None
            refresh.set_result(None)

    def refresh(self, connector_briefs: int) -> None:
        """Ask Garmin for what is due and store it. Blocks; runs in the refresh thread."""
        today = dates.today()
        for wait, fetch, failed in (
            (self._schedule.brief_wait, self._refresh_brief, self._schedule.failed_brief),
            (self._schedule.list_wait, self._refresh_list, self._schedule.failed_list),
        ):
            record = self._store.get(today)
            with self._lock:
                due = wait(_now(), record) == 0
            if not due:
                continue
            try:
                fetch(today, record)
            except Exception as error:  # noqa: BLE001 - whatever it is, the stored data stays
                code = self._failed(error)
                with self._lock:
                    # A brief the connector got meanwhile is newer than this failure.
                    if connector_briefs == self._connector_briefs:
                        failed(_now(), code)

    def _spend(self, calls: int) -> None:
        with self._lock:
            self._schedule.spend(_now(), calls)

    def _refresh_brief(self, today: date, record: Record | None) -> None:
        """The day's brief; before the night's sleep is there, one call to see whether it is."""
        day = today.isoformat()
        calls = BRIEF_CALLS
        if needs_probe(record):
            self._spend(PROBE_CALLS)
            night = health.get_sleep(day)["nights"][0]
            if health.failed_parts({"sleep": night}):
                raise auth.GarminUnavailable("sleep")
            if night["total_min"] is not None:
                calls -= PROBE_CALLS  # the brief takes the sleep from the D7 cache
            else:
                with self._lock:
                    forced = self._schedule.no_sleep(_now())
                if not forced:
                    return
        self._spend(calls)
        brief, failed = health.brief_and_failures(day)
        if not self._store_brief(brief, failed):
            raise auth.GarminUnavailable("brief")
        with self._lock:
            if failed:
                self._schedule.got_parts(_now())
            else:
                self._store.update(
                    today, lambda old, _: old and self._schedule.got_brief(_now(), old)
                )

    def _refresh_list(self, today: date, _record: Record | None) -> None:
        self._spend(LIST_CALLS)
        listed = {"last_workout": self._fetch_last_workout(today), "listed_at": _timestamp()}
        self._store.update(today, lambda old, _: old and {**old, **listed})
        with self._lock:
            self._schedule.got_list(_now())

    def _failed(self, error: Exception) -> str:
        code = _error_code(error)
        logger.warning("Widget refresh failed: %s (%s)", code, type(error).__name__)
        return code

    def _store_brief(self, brief: dict[str, Any], failed_parts: set[str]) -> bool:
        """Store the brief's report, merged with the day's stored one unless that is better.
        False when Garmin failed for a part about the day and the other parts add nothing to what
        is stored."""
        degraded = not failed_parts.isdisjoint(PART_FIELDS)
        failed = False

        def merge(old: Record | None, previous: Record | None) -> Record | None:
            nonlocal failed
            if old is None:
                report = build_report(brief, failed_parts)
                failed = degraded and _is_empty(report)
                workout = previous and previous["last_workout"]
                return None if failed else new_record(report, workout)
            kept = old["report"]
            report = build_report(brief, failed_parts, kept)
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
        """The contract's JSON from today's `record`; without one, with yesterday's report as
        `previous` and its workout."""
        with self._lock:
            day = self._schedule.day(_now())
            failure, asked = day.failure, day.probes > 0
            held = self._schedule.back_off_code(_now())
        previous = self._store.get(today - timedelta(days=1))
        source = record or previous
        if source is None:
            if failure is not None or not asked:
                raise Unavailable(failure or held or UNAVAILABLE)
            source = new_record({}, None)  # Garmin answered: the night is not there yet

        last = source["last_workout"]
        following = next_workout(last, self._cycle)
        # No workout today is known only from a recent list, and not when the stored workout has
        # left the cycle.
        listed_at = record and record["listed_at"]
        listed = listed_at is not None and 0 <= _age(listed_at) <= LIST_CURRENT_SECONDS
        if last is not None and following is None:
            last, listed = None, False
        trained_today = False if listed else None
        if last is not None and last["date"] == today.isoformat():
            trained_today = True

        fields = ("date", "verdict", "readiness", "sleep", "hrv", "body_battery", "resting_hr")
        return {
            **(record["report"] if record else _empty_report(today.isoformat())),
            "stale": failure is not None,
            "next_workout": following,
            "last_workout": last,
            "trained_today": trained_today,
            "previous": previous and {field: previous["report"][field] for field in fields},
        }

    def next_delay(self) -> float:
        """Seconds until the background task's next refresh."""
        record = self._store.get(dates.today())
        with self._lock:
            return max(self._schedule.next_wait(_now(), record), 1)


# --- background task -----------------------------------------------------------------------


async def keep_fresh(
    widget: Widget, sleep: Callable[[float], Awaitable[None]] = anyio.sleep
) -> None:
    """Refresh the stored report forever, in the daytime; runs inside the app's lifespan.

    It shares the refresh with `/widget` requests. Cancelling it at shutdown does not wait for a
    Garmin call that is still running.
    """
    while True:
        try:
            refresh = widget.start_refresh()
            if refresh is not None:
                await _finished(refresh)
            delay = widget.next_delay()
        except Exception as error:  # noqa: BLE001 - the loop must outlive any bug in one pass
            logger.warning("Background report failed: %s", type(error).__name__)
            delay = until_daytime(_now(), FAILURE_PAUSES[0])
        await sleep(delay)
